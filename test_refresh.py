import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("relay", Path(__file__).with_name("cap-context.py"))
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)


class RefreshTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, PI_CODING_AGENT_DIR=str(self.root), HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        (self.root / "models.yml").write_text("""providers:
  cctq:
    api: openai-responses
    apiKey: TEST_KEY
    baseUrl: https://example.invalid/v1
""")

    def refresh(self, model):
        rows = [{"provider": "cctq", "id": model}] if model else []
        with patch.object(relay, "discover", return_value=rows), patch.object(relay, "upstream_windows", return_value=None):
            return relay.refresh()

    def snapshot(self):
        return {name: (self.root / name).read_bytes() for name in (
            "models.yml", "config.yml", "relay-policy.json", ".relay-windows.json",
            "extensions/smart-provider/channels.json")}

    def test_refresh(self):
        self.assertTrue(self.refresh("gpt-6-astra"))
        before = self.snapshot()
        self.assertIn(b"router/gpt-6-astra", before["config.yml"])
        self.assertIn("gpt-6-astra", json.loads(before["extensions/smart-provider/channels.json"])["models"])
        with self.assertRaisesRegex(SystemExit, "No Astra or Sol"):
            self.refresh("gpt-6-luna")
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.refresh(None))
        self.assertEqual(before, self.snapshot())

        replace = os.replace

        def fail_policy(src, dest):
            if dest == self.root / "relay-policy.json":
                raise OSError("policy write failed")
            replace(src, dest)

        with patch.object(os, "replace", fail_policy), self.assertRaisesRegex(OSError, "policy write failed"):
            self.refresh("gpt-6-sol")
        self.assertEqual(before, self.snapshot())
        self.assertTrue(self.refresh("gpt-6-sol"))
        self.assertIn(b"router/gpt-6-sol", self.snapshot()["config.yml"])

    def test_invalid_first_refresh(self):
        original = (self.root / "models.yml").read_bytes()
        with self.assertRaisesRegex(SystemExit, "No Astra or Sol"):
            self.refresh("gpt-6-luna")
        self.assertEqual(original, (self.root / "models.yml").read_bytes())
        self.assertFalse((self.root / "extensions/smart-provider/channels.json").exists())

    def test_upgrade(self):
        path = self.root / "models.yml"
        custom = "  local: # router\n    api: openai-responses\n    apiKey: LOCAL_KEY\n    baseUrl: https://example.invalid/v1\n"
        path.write_text("providers:\n" + custom)
        relay.install(self.root)
        merged = path.read_text()
        self.assertIn(custom, merged)
        self.assertEqual(set(relay.parse_models(merged)[0]), set(relay.parse_models(relay.template())[0]) | {"local"})
        relay.install(self.root)
        self.assertEqual(merged, path.read_text())
        conflict = merged.replace("CCTQ_GPT_API_KEY", "DIFFERENT_KEY")
        path.write_text(conflict)
        with self.assertRaisesRegex(SystemExit, "cctq.apiKey"):
            relay.install(self.root)
        self.assertEqual(conflict, path.read_text())

    def test_templates(self):
        root = Path(__file__).parent
        self.assertEqual(relay.yaml.safe_load(relay.read(root / "models.yml")),
                         relay.yaml.safe_load(relay.template(windows=True)))
        metadata, _, _ = relay.parse_models(relay.template())
        profile = json.loads(relay.read(root / "llm-router/smart-provider/channels.agent-setup.json"))
        self.assertEqual(relay.router_catalog({}, metadata)["providers"], profile["providers"])

    def test_custom_yaml(self):
        original = """providers:
    'my-relay': # router expensive
        api: 'openai-responses' # comment
        baseUrl: 'https://example.invalid/v1'
        apiKey: 'CUSTOM_KEY'
        headers: {User-Agent: 'test # 1'}
    other:
        models: [{id: not-managed}]
"""
        meta, _, spans = relay.parse_models(original)
        self.assertEqual(list(meta), ["my-relay"])
        self.assertEqual(meta["my-relay"]["headers"]["User-Agent"], "test # 1")
        self.assertEqual(meta["my-relay"]["tier"], "expensive")
        cards = {"my-relay": {"a": {"id": "a", "contextWindow": 4096}}}
        rendered = relay.render_models(original, spans, cards)
        _, saved, updated = relay.parse_models(rendered)
        self.assertEqual(saved, cards)
        self.assertEqual(relay.render_models(rendered, updated, {}), original)
        for bad in ("api: duplicate", "models: []", "headers: ["):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                relay.parse_models(original.replace("    other:", "        " + bad + "\n    other:"))
