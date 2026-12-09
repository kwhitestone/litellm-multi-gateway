"""Claude client aliases and actual deployment names on optional backends."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import yaml
from manage import backends_store, routes


CLAUDE = "claude-haiku-4-5-20251001 claude-sonnet-4-6 claude-sonnet-5 claude-opus-4-8 claude-opus-5 claude-opus-5-5 claude-fable-5 claude-sonnet-5-5 claude-fable-5-2".split()
GPT = "gpt-6.2-astra gpt-6.2-sol gpt-6-astra gpt-5.5 gpt-5.6 gpt-5.6-sol gpt-5.6-terra gpt-5.6-luna gpt-6.1-sol".split()


def backend(provider, names):
    return {
        "api_base": "https://example.invalid",
        "key_env": "TEST_KEY",
        "models": {m: {"litellm_model": f"{provider}/{m}"} for m in names},
    }


class BackendCatalogTest(unittest.TestCase):
    def setUp(self):
        self.gc = routes._load_gen_config()
        self.enterContext(patch.object(backends_store, "GEN_CONFIG", Path(self.gc.__file__)))
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "backends.yaml"
        self.enterContext(patch.object(routes, "_BACKENDS_PATH", path))
        self.backends = {
            "outsource_anthropic": backend("anthropic", CLAUDE),
            "outsource_openai": backend("openai", GPT),
        }
        self.backends["outsource_anthropic"]["mapping"] = {"*": "claude-sonnet-5-5", "claude-fable-5-2": "claude-fable-5-2"}
        self.backends["outsource_openai"]["mapping"] = {"*": "gpt-6-astra"}

    def config(self):
        cfg = {"backends": self.backends}
        routes._BACKENDS_PATH.write_text(yaml.safe_dump(cfg, sort_keys=False))
        return cfg

    def test_outsourcing_save_generate_and_manage_mappings(self):
        cfg = self.config()
        content = routes._BACKENDS_PATH.read_text()
        conn = MagicMock()
        with patch.object(backends_store.pgschema, "ensure"), patch.object(backends_store, "_connect", return_value=conn):
            backends_store.save(content)
        self.assertEqual(conn.cursor.return_value.__enter__.return_value.execute.call_args.args[1], (content,))
        conn.commit.assert_called_once()
        self.assertEqual(self.gc.claude_names(cfg), CLAUDE)
        deployments = {f"{b}-{m}": spec["litellm_model"] for b,v in self.backends.items() for m,spec in v["models"].items()}
        generated = yaml.safe_load(self.gc.gen_multi_yaml(cfg))["model_list"]
        self.assertEqual(len(generated), 18)
        self.assertEqual({m["model_name"]: m["litellm_params"]["model"] for m in generated}, deployments)
        for b in self.backends:
            aliases, allowed = routes._resolve_aliases(self.gc, b)
            self.assertEqual(set(aliases), set(CLAUDE))
            self.assertEqual(set(allowed), set(CLAUDE) | {f"{b}-{m}" for m in self.backends[b]["models"]})
            self.assertTrue(set(aliases.values()) <= deployments.keys())
        self.assertEqual(self.gc.resolve_mapping("outsource_anthropic", cfg)["claude-fable-5-2"], "outsource_anthropic-claude-fable-5-2")
        aliases, models = routes._resolve_aliases(self.gc, ",".join(self.backends))
        self.assertEqual(set(models), set(CLAUDE) | deployments.keys())
        self.assertTrue(set(aliases.values()) <= deployments.keys())

    def test_identity_only_exposes_models_present_on_selected_backend(self):
        del self.backends["outsource_openai"]["mapping"]
        self.config()
        aliases, allowed = routes._resolve_aliases(self.gc, "outsource_openai")
        self.assertEqual(aliases, {})
        self.assertEqual(set(allowed), {f"outsource_openai-{m}" for m in GPT})

    def test_empty_backend_is_rejected(self):
        self.backends["outsource_anthropic"]["models"].clear()
        self.config()
        with self.assertRaises(ValueError):
            backends_store.validate(routes._BACKENDS_PATH.read_text())

    def test_legacy_catalog_has_precedence(self):
        self.backends["claude"] = backend("anthropic", ["claude-legacy"])
        cfg = self.config()
        self.assertEqual(self.gc.claude_names(cfg), ["claude-legacy"])
        self.assertEqual(routes._resolve_aliases(self.gc, "claude"), ({"claude-legacy": "claude-legacy"}, []))

    def test_without_claude_models_only_direct_names_are_granted(self):
        del self.backends["outsource_anthropic"]
        cfg = self.config()
        self.assertEqual(self.gc.claude_names(cfg), [])
        aliases, allowed = routes._resolve_aliases(self.gc, "outsource_openai")
        self.assertEqual(aliases, {})
        self.assertEqual(set(allowed), {f"outsource_openai-{m}" for m in GPT})
        backends_store.validate(routes._BACKENDS_PATH.read_text())
        self.backends["outsource_openai"]["mapping"]["*"] = "missing"
        self.config()
        with self.assertRaises(ValueError):
            backends_store.validate(routes._BACKENDS_PATH.read_text())
