"""Refresh OMP relay catalogs, context budgets, price estimates and failover."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
if os.name != "nt":
    import fcntl

LIMIT = 272_000
def context_cap():
    override = os.environ.get("OMP_CONTEXT_CAP")
    if override is not None:
        return override != "0"
    agent = Path(os.environ.get("PI_CODING_AGENT_DIR", Path.home() / ".omp/agent"))
    try:
        return (agent / "extensions/smart-provider/.context-cap").read_text().strip() != "0"
    except OSError:
        return True


CAP_ENABLED = context_cap()
ORDER = ("micu-cheap", "cctq", "cctq-exp", "micu")
GEMINI_ORDER = ("4zapi",)
ROUTER_ORDER = (*ORDER, *GEMINI_ORDER, "sjtu")
MULTIPLIER = {"cctq": .2, "micu-cheap": .2, "cctq-exp": .3, "micu": .5}
FIELDS = ("input", "output", "cacheRead", "cacheWrite")
# Standard text rates per million. CCTQ's Dec 9 public /api/pricing
# (model_ratio * 2, before the Codex-Plus group multiplier).
CCTQ_BASE = {
    "gpt-6.1-sol": (2, 10, .1, 2.5), "gpt-6-sol": (2, 10, .2, 2.5),
    "gpt-6-astra": (10, 50, 1, 12.5), "gpt-5.6-sol": (5, 30, .5, 6.25),
    "gpt-5.6-terra": (2, 12, .2, 2.5), "gpt-6-luna": (.1, .5, .01, .125),
    "gpt-5.6-luna": (.2, 1.2, .02, .25),
    # For tiered_expr rows use the actual short-context billing expression.
    "gpt-6.2-sol": (2, 10, .1, 2.5), "gpt-6.2-astra": (8, 40, .4, 10),
    "gpt-6.1-terra": (1, 5, .05, 1.25),
}
# Published MICU /api/ratio_config rows with complete standard text rates.
MICU_BASE = {"gpt-6.1-sol": (2, 10, .1, 2.5), "gpt-6-astra": (10, 50, 1, 12.5),
             "gpt-6-sol": (2, 10, .2, 2.5), "gpt-5.6-terra": (2, 12, .2, 2.5),
             "gpt-5.6-luna": (.2, 1.2, .02, .25)}
BLOCK = re.compile(r"^    # agent-setup context limits\n.*?^    # end context limits\n", re.M | re.S)
PROVIDER = re.compile(r"^  (" + "|".join(map(re.escape, ROUTER_ORDER)) +
                      r"|[A-Za-z0-9_.-]+(?=:[ \t]+# router(?: expensive)?[ \t]*$)):[ \t]*(?:# router(?: expensive)?)?[ \t]*$", re.M)


def provider_metadata(config):
    metadata = {}
    for match in PROVIDER.finditer(config):
        end = re.search(r"^  \S[^\n]*:[ \t]*(?:#.*)?$", config[match.end():], re.M)
        block = config[match.end():match.end() + end.start()] if end else config[match.end():]
        values = {key: value for key, value in re.findall(
            r"^    (baseUrl|api|apiKey):\s*(\S+)\s*$", block, re.M)}
        if all(key in values for key in ("baseUrl", "api", "apiKey")):
            api = values["api"]
            protocol = "anthropic" if api.startswith("anthropic-") else "google" if api.startswith("google-") else "openai"
            metadata[match[1]] = {"baseUrl": values["baseUrl"], "api": api,
                                  "apiKeyEnv": values["apiKey"], "protocol": protocol}
            if match[0].rstrip().endswith("# router expensive"):
                metadata[match[1]]["tier"] = "expensive"
            user_agent = re.search(r"^    headers:\n(?:      [^\n]*\n)*?      User-Agent: ([^\n]+)$", block, re.M)
            if user_agent:
                metadata[match[1]]["headers"] = {"User-Agent": user_agent[1].strip()}
    return metadata


def _router_entry(provider, config):
    entry = {**config, "id": provider}
    if provider in ("cctq-exp", "micu"):
        entry["tier"] = "expensive"
    return entry


def router_providers(metadata):
    providers = []
    for provider in dict.fromkeys((*ROUTER_ORDER, *metadata)):
        config = metadata.get(provider)
        if not config:
            continue
        entry = _router_entry(provider, config)
        if provider in GEMINI_ORDER:
            entry["include"] = ["^gemini-"]
        elif provider == "sjtu":
            entry["exclude"] = ["^gemini-", "^gpt-"]
        elif provider in ORDER:
            entry["exclude"] = ["^gemini-"]
        providers.append(entry)
    return providers


def router_catalog(catalogs, metadata):
    models = {}
    for provider in dict.fromkeys((*ROUTER_ORDER, *metadata)):
        config = metadata.get(provider)
        if not config:
            continue
        for name, card in catalogs.get(provider, {}).items():
            if provider in ROUTER_ORDER and name.startswith("gemini-") != (provider in GEMINI_ORDER):
                continue
            if provider == "sjtu" and name.startswith("gpt-"):
                continue
            if not isinstance(card.get("contextWindow"), int) or card["contextWindow"] <= 0:
                continue
            model = models.setdefault(name, {"channels": [], "contextWindow": card["contextWindow"],
                                             "maxTokens": card.get("maxTokens") or min(8192, card["contextWindow"]),
                                             "reasoning": bool(card.get("reasoning"))})
            model["contextWindow"] = min(model["contextWindow"], card["contextWindow"])
            if isinstance(card.get("maxTokens"), int) and card["maxTokens"] > 0:
                model["maxTokens"] = min(model["maxTokens"], card["maxTokens"])
            model["reasoning"] = model["reasoning"] or bool(card.get("reasoning"))
            channel = _router_entry(provider, config)
            channel["upstreamModel"] = name
            channel["isReasoning"] = bool(card.get("reasoning"))
            model["channels"].append(channel)
    providers = router_providers(metadata)
    result = {
        "discovery": {"contextWindow": LIMIT, "maxTokens": 8192,
                      **({"maxContextWindow": LIMIT} if CAP_ENABLED else {})},
        "providers": providers,
    }
    if models:
        result["models"] = models
    return result


def write_router_catalog(agent, catalogs, metadata):
    path = agent / "extensions" / "smart-provider" / "channels.json"
    config = router_catalog(catalogs, metadata)
    if not config.get("providers") and not config.get("models"):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    replace(path, read(path), json.dumps(config, indent=2, ensure_ascii=True) + chr(10))
    return True


def read(path):
    return path.read_text(encoding="utf-8-sig") if path.is_file() else ""


def replace(path, old, new):
    if new == old:
        return
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as f:
        f.write(new)
    try:
        current = read(path)
        if current == new:
            return
        if current != old:
            raise SystemExit(f"{path.name} changed during refresh. Retry.")
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def remove_legacy_workflow(agent):
    path = agent / "AGENTS.md"
    if not path.is_file():
        return
    original = read(path)
    nl = chr(10)
    pattern = r"<!-- BEGIN agent-setup workflow -->.*?<!-- END agent-setup workflow -->"
    updated, count = re.subn(pattern, "", original, flags=re.S)
    if not count:
        return
    cleaned = updated.strip()
    if cleaned:
        replace(path, original, cleaned + nl)
    else:
        path.unlink(missing_ok=True)


def native_config(agent, policy):
    state = agent / "relay-policy.json"
    desired = json.dumps(policy, sort_keys=True)
    dest = agent / "config.yml"
    previous = read(state)
    if previous == desired and dest.exists():
        return
    original = read(dest)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "config.yml"
        path.write_text(original, encoding="utf-8")
        env = {**os.environ, "PI_CODING_AGENT_DIR": folder}
        for key, value in policy.items():
            cmd = ["omp", "config"]
            if isinstance(value, dict):
                current = subprocess.check_output(cmd + ["get", key, "--json"], cwd=folder, env=env)
                merged = json.loads(current)["value"] or {}
                formerly_managed = json.loads(previous or "{}").get(key, {})
                for removed in formerly_managed.keys() - value.keys():
                    if merged.get(removed) == formerly_managed[removed]:
                        del merged[removed]
                merged.update(value)
                value = merged
            subprocess.run(cmd + ["set", key, json.dumps(value)], check=True,
                           cwd=folder, env=env, stdout=subprocess.DEVNULL)
        replace(dest, original, read(path))
    replace(state, previous, desired)


def routing(catalogs):
    # A model's availability is independent of which relay is first for it.
    available = {name for provider in catalogs if provider not in (*GEMINI_ORDER, "sjtu") for name in catalogs.get(provider, {})}
    families = {}
    for name in available:
        match = re.fullmatch(r"gpt-(\d+(?:\.\d+)*)-(astra|sol)", name)
        if match:
            version = tuple(map(int, match[1].split(".")))
            family = match[2]
            if family not in families or version > families[family][0]:
                families[family] = (version, name)
    if not families:
        raise SystemExit("No Astra or Sol in the GPT catalogs; cannot configure workers. Refresh the relay catalogs.")
    worker = "router/" + (families.get("astra") or families["sol"])[1]
    roles = dict.fromkeys(("default", "plan", "slow", "smol"), worker)
    workers = dict.fromkeys(("task", "reviewer", "security-reviewer", "scout", "sonic"), worker)
    chains = {role: [] for role in roles}
    return {"modelRoles": roles, "task.agentModelOverrides": workers, "cycleOrder": ["smol", "default", "slow"],
            "defaultThinkingLevel": "medium", "retry.enabled": False, "retry.maxRetries": 0,
            "retry.modelFallback": False, "retry.rateLimitWalksChain": False,
            "retry.fallbackChains": chains, "providers.cacheRetention": "auto", "advisor.enabled": False}


def model_card(row, provider, fx):
    card = {"id": row["id"]}
    for key in ("name", "maxTokens", "input", "reasoning"):
        if row.get(key) is not None:
            card[key] = row[key]
    if provider not in MULTIPLIER:
        return card
    base = (CCTQ_BASE if provider in ("cctq", "cctq-exp") else MICU_BASE).get(row["id"])
    if not base:
        rates = row.get("cost") or {}
        if rates.get("input", 0) > 0 and all(isinstance(rates.get(k), (int, float)) for k in FIELDS):
            base = [rates[k] for k in FIELDS]
    if base:
        card["cost"] = {key: round(rate * MULTIPLIER[provider] / fx, 10)
                        for key, rate in zip(FIELDS, base)}
    return card


def upstream_windows(config, dotenv):
    # Only raw model metadata can distinguish an omitted window from an explicit 128K.
    name = config["apiKeyEnv"]
    key = os.environ.get(name) or dotenv.get(name)
    url = urlsplit(config["baseUrl"])
    if not key or url.scheme != "https" or not url.hostname:
        return None
    conn = HTTPSConnection(url.hostname, url.port, timeout=5)
    try:
        headers = {"User-Agent": "agent-setup/1", **config.get("headers", {}),
                   "Authorization": "Bearer " + key}
        conn.request("GET", url.path.rstrip("/") + "/models", headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            return None
        payload = json.load(response)
        rows = payload.get("data", payload.get("models")) if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            return None
        fields = ("context_length", "contextWindow", "context_window", "max_context_length", "inputTokenLimit")
        windows = {}
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("id"), str):
                windows[row["id"]] = next((row[k] for k in fields if type(row.get(k)) is int and row[k] > 0), LIMIT)
        return windows
    except (HTTPException, OSError, ValueError):
        return None
    finally:
        conn.close()


def apply_windows(agent, catalogs, metadata, saved, local):
    path = agent / ".relay-windows.json"
    raw = json.loads(read(path) or "{}")
    dotenv = {}
    for line in read(agent / ".env").splitlines():
        key, _, value = line.partition("=")
        dotenv[key.strip()] = value.strip().strip("\"'")
    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = {p: pool.submit(upstream_windows, metadata[p], dotenv) for p in catalogs if p in metadata and not local}
        for provider, cards in catalogs.items():
            windows = jobs[provider].result() if provider in jobs else None
            for name, card in cards.items():
                previous = raw.setdefault(provider, {})
                size = (windows or {}).get(name, previous.get(name, saved.get((provider, name), LIMIT)))
                previous[name] = size
                card["contextWindow"] = min(size, LIMIT) if CAP_ENABLED else size


    replace(path, read(path), json.dumps(raw))


def discover(agent, base):
    with tempfile.TemporaryDirectory() as temp:
        probe = Path(temp)
        (probe / "models.yml").write_text(base, encoding="utf-8")
        if (agent / ".env").is_file():
            shutil.copyfile(agent / ".env", probe / ".env")
        try:
            result = subprocess.run(["omp", "models", "--no-extensions", "--json"], cwd=probe,
                                    env={**os.environ, "PI_CODING_AGENT_DIR": temp},
                                    stdout=subprocess.PIPE, check=True, timeout=45)
            rows = json.loads(result.stdout)["models"]
        except (subprocess.SubprocessError, ValueError, KeyError) as error:
            print(f"Discovery unavailable ({type(error).__name__}); using saved relay catalogs.", file=sys.stderr)
            rows = []
    return rows


def refresh(local=False):
    agent = Path(os.environ.get("PI_CODING_AGENT_DIR", Path.home() / ".omp/agent")).resolve()
    config = agent / "models.yml"
    original = read(config)
    base = BLOCK.sub("", original)
    providers = PROVIDER.findall(base)
    if not providers:
        return
    remove_legacy_workflow(agent)
    if re.search(r"^    (modelOverrides|models):", base, re.M):
        raise SystemExit("Existing model overrides or static models require a manual merge.")
    fx = float(os.environ.get("OMP_CNY_PER_USD", "7"))
    if not math.isfinite(fx) or fx <= 0:
        raise SystemExit("OMP_CNY_PER_USD must be positive and finite.")
    catalogs = {}
    metadata = provider_metadata(base)
    # Restore the last usable roster independently for each failed relay.
    for match in PROVIDER.finditer(original):
        following = re.search(r"^  \S", original[match.end():], re.M)
        end = match.end() + following.start() if following else len(original)
        block = BLOCK.search(original, match.end(), end)
        if block:
            for line in block[0].splitlines():
                if line.startswith("      - {"):
                    card = json.loads(line[8:])
                    catalogs.setdefault(match[1], {})[card["id"]] = card
    saved = {(p, name): card["contextWindow"] for p, cards in catalogs.items() for name, card in cards.items()}
    rows = []
    if not local:
        rows = discover(agent, base)
    # Merge per relay below.
    for provider in providers:
        fresh = {r["id"]: model_card(r, provider, fx) for r in rows if r["provider"] == provider
                 and (provider not in GEMINI_ORDER or r["id"].startswith("gemini-"))
                 }
        if fresh:
            catalogs[provider] = fresh
    if not any(catalogs.get(p) for p in providers):
        if (agent / "relay-policy.json").exists():
            print("Relay catalogs unavailable; keeping the last routing policy.", file=sys.stderr)
            return
        raise SystemExit("No usable GPT relay catalog yet. Check the imported keys and network, then rerun omp.")

    apply_windows(agent, catalogs, metadata, saved, local)

    def insert(match):
        cards = catalogs.get(match[1])
        if not cards:
            return match[0]
        lines = [match[0], "    # agent-setup context limits", "    models:"]
        for name in sorted(cards):
            lines.append("      - " + json.dumps(cards[name], ensure_ascii=True))
        lines.append("    modelOverrides:")
        for name, card in sorted(cards.items()):
            props = {k: card[k] for k in ("contextWindow", "cost") if k in card}
            lines.append(f"      {json.dumps(name)}: {json.dumps(props)}")
        lines.append("    # end context limits")
        return "\n".join(lines)
    replace(config, original, PROVIDER.sub(insert, base))
    write_router_catalog(agent, catalogs, metadata)
    policy = routing(catalogs)
    if policy:
        native_config(agent, policy)


    return bool(rows)


def main():
    agent = Path(os.environ.get("PI_CODING_AGENT_DIR", Path.home() / ".omp/agent")).resolve()
    channels = agent / "extensions/smart-provider/channels.json"
    stamp = agent / ".relay-refresh"
    if os.name == "nt":
        # PowerShell runs discovery under op run; do not detach a credential-bearing worker.
        refresh()
        return
    startup = "--refresh" not in sys.argv
    try:
        cached = json.loads(read(channels) or "{}")
    except ValueError:
        cached = {}
    ready = cached.get("models") and (agent / "relay-policy.json").is_file() and (agent / "config.yml").is_file()
    if startup and ready:
        if bool(cached.get("discovery", {}).get("maxContextWindow")) != CAP_ENABLED:
            with (agent / ".relay-lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                refresh(local=True)
        if not stamp.exists() or time.time() - stamp.stat().st_mtime >= 6 * 3600:
            subprocess.Popen([sys.executable, __file__, "--refresh", "--background"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        return
    with (agent / ".relay-lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if "--background" in sys.argv else 0))
        except BlockingIOError:
            return
        if refresh():
            stamp.touch()
        elif ready and "--refresh" in sys.argv:
            raise SystemExit("Discovery unavailable; keeping cached models.")


if __name__ == "__main__":
    main()
