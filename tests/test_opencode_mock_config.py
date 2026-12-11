from __future__ import annotations

import json
import pathlib
import unittest

from scripts.opencode_mock_server import MODEL_ID


ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / ".github" / "opencode-mock-system-config.json"


class OpenCodeMockProviderConfigTests(unittest.TestCase):
    def test_mock_overrides_existing_catalog_model_without_creating_alias(self):
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(config["model"], "opencode/big-pickle")
        self.assertEqual(set(config["providers"]), {"opencode"})
        provider = config["providers"]["opencode"]
        self.assertNotIn("package", provider)
        self.assertNotIn("canonical", provider)
        self.assertEqual(set(provider["models"]), {"big-pickle"})
        model = provider["models"]["big-pickle"]

        # Reuse the existing big-pickle catalog entry directly; do not create a new model ID.
        # The model-level body override is the name sent to our deterministic mock.
        self.assertEqual(model["modelID"], "big-pickle")
        self.assertEqual(model["package"], "@opencode/ai/providers/openai-compatible")
        self.assertEqual(model["settings"]["baseURL"], "http://127.0.0.1:8765/v1")
        self.assertEqual(model["body"]["model"], MODEL_ID)
        self.assertIs(model["settings"]["apiKey"], False)
        self.assertNotIn("headers", model)
        self.assertNotIn("env", provider)

    def test_mock_model_remains_loopback_only_and_tool_capable(self):
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        model = config["providers"]["opencode"]["models"]["big-pickle"]

        self.assertEqual(model["settings"]["baseURL"], "http://127.0.0.1:8765/v1")
        self.assertTrue(model["capabilities"]["tools"])
        self.assertEqual(model["capabilities"]["input"], ["text"])
        self.assertEqual(model["capabilities"]["output"], ["text"])
        self.assertEqual(
            config["policies"],
            [
                {"action": "provider.use", "resource": "*", "effect": "deny"},
                {"action": "provider.use", "resource": "opencode", "effect": "allow"},
                {"action": "tool.use", "resource": "*", "effect": "deny"},
                {"action": "tool.use", "resource": "read:/workspace/*", "effect": "allow"},
                {"action": "tool.use", "resource": "edit:/workspace/*", "effect": "allow"},
                {"action": "tool.use", "resource": "external_directory:*", "effect": "deny"},
                {"action": "mcp.use", "resource": "*", "effect": "deny"},
                {"action": "skill.use", "resource": "*", "effect": "deny"},
                {"action": "plugin.use", "resource": "*", "effect": "deny"},
                {"action": "websearch.use", "resource": "*", "effect": "deny"},
                {"action": "integration.connect", "resource": "*", "effect": "deny"},
                {"action": "integration.use", "resource": "*", "effect": "deny"},
                {"action": "experimental.server.pair", "resource": "*", "effect": "deny"},
            ],
        )


if __name__ == "__main__":
    unittest.main()
