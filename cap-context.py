"""Refresh OMP relay catalogs, context budgets, price estimates and failover."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit
import hashlib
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

try:
    import yaml
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent / "yaml-deps"))
    try:
        import yaml
    except ImportError:
        raise SystemExit("Install PyYAML 6: python -m pip install PyYAML==6.0.2") from None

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
# Insertion order is failover priority. The Windows vault template also includes SJTU.
RELAYS = {
    "micu-cheap": dict(service="micu", key="MICU_GPT_CHEAP_API_KEY", multiplier=.2),
    "cctq": dict(service="cctq", key="CCTQ_GPT_API_KEY", multiplier=.2),
    "cctq-exp": dict(service="cctq", key="CCTQ_GPT_EXP_API_KEY", multiplier=.3, expensive=True, optional=True),
    "micu": dict(service="micu", key="MICU_GPT_API_KEY", multiplier=.5, expensive=True),
    "4zapi": dict(service="4zapi", key="FOURZAPI_API_KEY", optional=True),
    "sjtu": dict(service="sjtu", key="SJTU_API_KEY", optional=True, windows=True),
}
SERVICES = {
    "micu": dict(baseUrl="https://www.micuapi.ai/v1", api="openai-responses",
                 headers={"User-Agent": "codex_cli_rs/0.77.0"}),
    "cctq": dict(baseUrl="https://www.cctq.ai/v1", api="openai-responses"),
    "4zapi": dict(baseUrl="https://4zapi.com/v1", api="openai-completions"),
    "sjtu": dict(baseUrl="https://models.sjtu.edu.cn/api/v1", api="openai-completions"),
}
FILTERS = {
    "micu": {"exclude": ["^gemini-"]}, "cctq": {"exclude": ["^gemini-"]},
    "4zapi": {"include": ["^gemini-"]}, "sjtu": {"exclude": ["^gemini-", "^gpt-"]},
}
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
RATES = {"micu": MICU_BASE, "cctq": CCTQ_BASE}
START = "# agent-setup context limits"
END = "# end context limits"


def template(windows=False):
    providers = {}
    for name, spec in RELAYS.items():
        if windows or not spec.get("windows"):
            providers[name] = {**SERVICES[spec["service"]], "apiKey": spec["key"], "authHeader": True,
                               "discovery": {"type": "openai-models-list", "injectV1": False}}
    return yaml.safe_dump({"providers": providers}, sort_keys=False)


class ModelLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, _ in node.value:
            if isinstance(key, yaml.ScalarNode):
                if key.value in seen:
                    raise SystemExit(f"Duplicate models.yml key at line {key.start_mark.line + 1}")
                seen.add(key.value)
        return super().construct_mapping(node, deep)


def parse_models(text):
    # YAML owns structure and scalar decoding. Source marks delimit edits so comments,
    # quoting, unrelated providers and user formatting never need to be serialized.
    loader = ModelLoader(text)
    try:
        root = loader.get_single_node()
        if root is None:
            return {}, {}, {}
        data = loader.construct_document(root)
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark else ""
        raise SystemExit("Invalid models.yml" + where) from None
    finally:
        loader.dispose()
    if not isinstance(data, dict) or not isinstance(data.get("providers", {}), dict):
        raise SystemExit("Expected a providers mapping in models.yml")
    section = next((v for k, v in root.value if k.value == "providers"), None)
    metadata, cards, spans = {}, {}, {}
    if not section:
        return metadata, cards, spans
    lines = text.splitlines(keepends=True)
    for key, node in section.value:
        name = key.value
        line = key.end_mark.line
        tail = lines[line][key.end_mark.column:].partition("#")[2].strip()
        if name not in RELAYS and tail not in ("router", "router expensive"):
            continue
        if not isinstance(node, yaml.MappingNode) or node.flow_style or node.start_mark.line <= line:
            raise SystemExit(f"Use a block mapping for provider {name}")
        values = data["providers"].get(name)
        if not isinstance(values, dict) or not all(isinstance(values.get(k), str) and values[k].strip()
                                                   for k in ("api", "baseUrl", "apiKey")):
            raise SystemExit(f"Invalid baseUrl, api or apiKey for provider {name}")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", values["apiKey"]):
            raise SystemExit(f"Expected an environment variable name for {name}.apiKey")
        api = values["api"]
        protocol = "anthropic" if api.startswith("anthropic-") else "google" if api.startswith("google-") else "openai"
        entry = dict(baseUrl=values["baseUrl"], api=api, apiKeyEnv=values["apiKey"], protocol=protocol)
        if RELAYS.get(name, {}).get("expensive") or tail == "router expensive":
            entry["tier"] = "expensive"
        headers = values.get("headers", {})
        if not isinstance(headers, dict):
            raise SystemExit(f"Expected a headers mapping for {name}")
        if "User-Agent" in headers:
            entry["headers"] = {"User-Agent": str(headers["User-Agent"])}
        metadata[name] = entry
        indent = " " * node.start_mark.column
        begin = end = line + 1
        # Older installers appended the block; refresh normally prepends it.
        for index in range(line + 1, min(len(lines), node.end_mark.line)):
            if lines[index].rstrip() != indent + START:
                continue
            if begin != end:
                raise SystemExit(f"Duplicate generated block for {name}")
            begin = index
            end = next((i + 1 for i in range(begin + 1, min(len(lines), node.end_mark.line))
                        if lines[i].rstrip() == indent + END), None)
            if end is None:
                raise SystemExit(f"Unclosed generated block for {name}")
        managed = {k.value for k, _ in node.value if begin < k.start_mark.line < end}
        if managed != ({"models", "modelOverrides"} if begin != end else set()):
            raise SystemExit(f"Unexpected generated fields for {name}")
        if (values.keys() & {"models", "modelOverrides"}) != managed:
            raise SystemExit(f"Existing model overrides or static models for {name} require a manual merge.")
        if managed:
            cards[name] = {row["id"]: row for row in values["models"]}
        spans[name] = begin, end, indent
    return metadata, cards, spans


def render_models(text, spans, catalogs):
    lines = text.splitlines(keepends=True)
    for name, (start, stop, indent) in reversed(list(spans.items())):
        cards = catalogs.get(name)
        block = []
        if cards:
            block = [START, "models:"]
            block.extend("  - " + json.dumps(cards[k]) for k in sorted(cards))
            block.append("modelOverrides:")
            for model, card in sorted(cards.items()):
                props = {k: card[k] for k in ("contextWindow", "cost") if k in card}
                block.append(f"  {json.dumps(model)}: {json.dumps(props)}")
            block.append(END)
        lines[start:stop] = [indent + line + "\n" for line in block]
    return "".join(lines)


def filters(name):
    return FILTERS[RELAYS[name]["service"]] if name in RELAYS else {}


def allowed(name, model):
    rules = filters(name)
    return (not rules.get("include") or any(re.search(p, model) for p in rules["include"])) and not any(
        re.search(p, model) for p in rules.get("exclude", ()))


def router_catalog(catalogs, metadata):
    models = {}
    for provider in dict.fromkeys((*RELAYS, *metadata)):
        config = metadata.get(provider)
        if not config:
            continue
        for name, card in catalogs.get(provider, {}).items():
            if not allowed(provider, name):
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
            channel = {**config, "id": provider}
            channel["upstreamModel"] = name
            channel["isReasoning"] = bool(card.get("reasoning"))
            model["channels"].append(channel)
    providers = [{**metadata[p], "id": p, **filters(p)} for p in dict.fromkeys((*RELAYS, *metadata)) if p in metadata]
    result = {
        "discovery": {"contextWindow": LIMIT, "maxTokens": 8192,
                      **({"maxContextWindow": LIMIT} if CAP_ENABLED else {})},
        "providers": providers,
    }
    if models:
        result["models"] = models
    return result


def publish(changes):
    # Stage every output before publishing. Undo only our own writes on failure.
    staged = []
    applied = []
    try:
        for path, old, new in changes:
            if read(path) != old:
                raise SystemExit(f"{path.name} changed during refresh. Retry.")
            if old == new:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            previous = path.read_bytes() if path.exists() else None
            with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as out:
                staged.append((path, previous, new, Path(out.name)))
                out.write(new)
        for path, previous, new, temp in staged:
            if (path.read_bytes() if path.exists() else None) != previous:
                raise SystemExit(f"{path.name} changed during refresh. Retry.")
            os.replace(temp, path)
            applied.append((path, previous, new, temp))
    except BaseException:
        for path, previous, new, temp in reversed(applied):
            if read(path) != new:
                continue
            if previous is None:
                path.unlink()
            else:
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as backup:
                    backup.write(previous)
                os.replace(backup.name, path)
        raise
    finally:
        for _, _, _, temp in staged:
            temp.unlink(missing_ok=True)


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
        return []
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
        return [(dest, original, read(path)), (state, previous, desired)]


def routing(available):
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
    spec = RELAYS.get(provider, {})
    if "multiplier" not in spec:
        return card
    base = RATES[spec["service"]].get(row["id"])
    if not base:
        rates = row.get("cost") or {}
        if rates.get("input", 0) > 0 and all(isinstance(rates.get(k), (int, float)) for k in FIELDS):
            base = [rates[k] for k in FIELDS]
    if base:
        card["cost"] = {key: round(rate * spec["multiplier"] / fx, 10)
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
    original = read(path)
    raw = json.loads(original or "{}")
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


    return path, original, json.dumps(raw)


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
    metadata, catalogs, spans = parse_models(original)
    if not metadata:
        return
    base = render_models(original, spans, {})
    fx = float(os.environ.get("OMP_CNY_PER_USD", "7"))
    if not math.isfinite(fx) or fx <= 0:
        raise SystemExit("OMP_CNY_PER_USD must be positive and finite.")
    saved = {(p, name): card["contextWindow"] for p, cards in catalogs.items() for name, card in cards.items()}
    rows = []
    if not local:
        rows = discover(agent, base)
    # Merge per relay below.
    for provider in metadata:
        fresh = {r["id"]: model_card(r, provider, fx) for r in rows if r["provider"] == provider
                 and allowed(provider, r["id"])
                 }
        if fresh:
            catalogs[provider] = fresh
    if not any(catalogs.get(p) for p in metadata):
        if (agent / "relay-policy.json").exists():
            print("Relay catalogs unavailable; keeping the last routing policy.", file=sys.stderr)
            return
        raise SystemExit("No usable GPT relay catalog yet. Check the imported keys and network, then rerun omp.")

    windows = apply_windows(agent, catalogs, metadata, saved, local)

    rendered = render_models(original, spans, catalogs)
    if parse_models(rendered)[0] != metadata:
        raise SystemExit("Generated models.yml changed relay metadata")
    catalog = router_catalog(catalogs, metadata)
    policy = routing(catalog.get("models", {}))
    channels = agent / "extensions/smart-provider/channels.json"
    changes = [(config, original, rendered),
               (channels, read(channels), json.dumps(catalog, indent=2) + "\n"), windows]
    changes.extend(native_config(agent, policy))
    publish(changes)
    remove_legacy_workflow(agent)


    return bool(rows)


def install(agent):
    path = agent / "models.yml"
    original = read(path)
    desired = template()
    if path.exists():
        _, cards, spans = parse_models(original)
        base = render_models(original, spans, {})
        if hashlib.sha256(base.encode()).hexdigest() in LEGACY:
            _, _, spans = parse_models(desired)
            desired = render_models(desired, spans, cards)
        else:
            official = yaml.safe_load(desired)["providers"]
            current = yaml.safe_load(base) or {}
            providers = current.get("providers", {})
            for name in official.keys() & providers.keys():
                expected, actual = official[name], providers[name]
                for field in ("baseUrl", "api", "apiKey", "authHeader"):
                    if actual.get(field, expected[field]) != expected[field]:
                        raise SystemExit(f"Conflict in providers.{name}.{field}; merge manually.")
            missing = {k: v for k, v in official.items() if k not in providers}
            if not missing:
                return
            root = yaml.compose(original, Loader=yaml.SafeLoader)
            section = next((v for k, v in root.value if k.value == "providers"), None) if root else None
            if section is None:
                desired = desired + original
            elif section.flow_style:
                if providers:
                    raise SystemExit("Use a block mapping for providers before upgrading.")
                # Managed providers require block mappings on refresh.
                desired = original[:section.start_mark.index] + "\n" + template().split("\n", 1)[1] + original[section.end_mark.index:]
            else:
                pos = section.start_mark.index - section.start_mark.column
                prefix = " " * section.start_mark.column
                block = yaml.safe_dump(missing, sort_keys=False)
                desired = original[:pos] + "".join(prefix + row for row in block.splitlines(True)) + original[pos:]
            parse_models(desired)
    publish([(path, original, desired)])


LEGACY = {
    "a4bdfa23dc2040651c375899c7d84b14329128a4fcaaad88bfda320c6aa55809",
    "6b9db52b7e4caf643d0f01b8efe740989735a0ecc34fce2c4f1d686a4c795535",
    "84e1a2204b7f299569c5bd824b048530421dd6c607d5caaca0af143b8a1e891f",
    "d28b46452c9c6b7327572e4554aad55ddb946969fbdd93706ce6ef196d411926",
    "d5fb23b465d1b7ea8c3674f7ab632cb1d56a265937217ff819643589d5504500",
}


def main():
    agent = Path(os.environ.get("PI_CODING_AGENT_DIR", Path.home() / ".omp/agent")).resolve()
    channels = agent / "extensions/smart-provider/channels.json"
    if sys.argv[1:] == ["--install"]:
        install(agent)
        return
    if sys.argv[1:] == ["--keys"]:
        print(json.dumps({"required": [p["key"] for p in RELAYS.values() if not p.get("optional")],
                          "optional": [p["key"] for p in RELAYS.values() if p.get("optional")]}))
        return
    if sys.argv[1:] == ["--export"]:
        root = Path(__file__).resolve().parent
        (root / "models.yml").write_text(template(windows=True), encoding="utf-8")
        metadata, _, _ = parse_models(template())
        profile = root / "llm-router/smart-provider/channels.agent-setup.json"
        exported = router_catalog({}, metadata)
        exported["discovery"]["maxContextWindow"] = LIMIT
        if json.loads(read(profile) or "{}") != exported:
            profile.write_text(json.dumps(exported, indent=2) + "\n", encoding="utf-8")
        return
    if sys.argv[1:] == ["--env-names"]:
        print(" ".join(p["key"] for p in RELAYS.values() if not p.get("windows")))
        return
    if len(sys.argv) == 3 and sys.argv[1] == "--import-env":
        output = ["\n# BEGIN agent-setup keys"]
        for spec in RELAYS.values():
            if spec.get("windows"):
                continue
            key = spec["key"]
            value = os.environ.get(key, "")
            if not value and spec.get("optional"):
                continue
            if not re.fullmatch(r"[a-zA-Z0-9_./+=:@%-]+", value):
                raise SystemExit(f"Missing or unsupported API key: {key}")
            output.append(f"{key}={value}")
        with open(sys.argv[2], "a", encoding="utf-8") as dest:
            print(*output, "# END agent-setup keys", sep="\n", file=dest)
        return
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
