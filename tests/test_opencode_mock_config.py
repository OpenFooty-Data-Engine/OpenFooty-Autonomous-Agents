from __future__ import annotations

import json
import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / ".github" / "opencode-mock-system-config.json"


class OpenCodeMockProviderConfigTests(unittest.TestCase):
    def test_mock_model_uses_explicit_local_provider_and_loopback_endpoint(self):
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(config["model"], "openfooty-local/mock-model")
        self.assertEqual(set(config["providers"]), {"openfooty-local"})
        provider = config["providers"]["openfooty-local"]
        self.assertEqual(provider["name"], "OpenFooty loopback mock")
        self.assertEqual(provider["package"], "@opencode/ai/providers/openai/chat")
        self.assertEqual(provider["settings"]["baseURL"], "http://127.0.0.1:8765/v1")
        self.assertEqual(set(provider["models"]), {"mock-model"})
        model = provider["models"]["mock-model"]

        self.assertEqual(model["name"], "OpenFooty deterministic mock model")
        self.assertEqual(model["capabilities"]["tools"], {"supported": True})
        self.assertEqual(model["capabilities"]["input"], ["text"])
        self.assertEqual(model["capabilities"]["output"], ["text"])
        self.assertEqual(model["cost"], {"input": 0, "output": 0})
        self.assertEqual(model["limit"], {"context": 8192, "output": 1024})
        self.assertNotIn("modelID", model)
        self.assertNotIn("body", model)
        self.assertNotIn("apiKey", model.get("settings", {}))
        self.assertNotIn("headers", provider)
        self.assertNotIn("env", provider)
        self.assertNotIn("env", model)

    def test_mock_model_remains_loopback_only_and_tool_capable(self):
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        model = config["providers"]["openfooty-local"]["models"]["mock-model"]

        self.assertEqual(config["providers"]["openfooty-local"]["settings"]["baseURL"], "http://127.0.0.1:8765/v1")
        self.assertTrue(model["capabilities"]["tools"]["supported"])
        self.assertEqual(model["capabilities"]["input"], ["text"])
        self.assertEqual(model["capabilities"]["output"], ["text"])
        self.assertEqual(
            config["policies"],
            [
                {"action": "provider.use", "resource": "*", "effect": "deny"},
                {"action": "provider.use", "resource": "openfooty-local", "effect": "allow"},
                {"action": "tool.use", "resource": "*", "effect": "deny"},
                {"action": "tool.use", "resource": "read:/workspace/*", "effect": "allow"},
                {"action": "tool.use", "resource": "edit:/workspace/*", "effect": "allow"},
                {"action": "tool.use", "resource": "external_directory:*", "effect": "deny"},
                {"action": "mcp.use", "resource": "*", "effect": "deny"},
                {"action": "skill.use", "resource": "*", "effect": "deny"},
                {"action": "plugin.use", "resource": "*", "effect": "deny"},
                {"action": "plugin.use", "resource": "opencode.models.dev", "effect": "allow"},
                {"action": "websearch.use", "resource": "*", "effect": "deny"},
                {"action": "integration.connect", "resource": "*", "effect": "deny"},
                {"action": "integration.use", "resource": "*", "effect": "deny"},
                {"action": "experimental.server.pair", "resource": "*", "effect": "deny"},
            ],
        )


if __name__ == "__main__":
    unittest.main()
