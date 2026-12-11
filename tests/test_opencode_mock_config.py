from __future__ import annotations

import json
import pathlib
import unittest

from scripts.opencode_mock_server import MODEL_ID


ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / ".github" / "opencode-mock-system-config.json"


class OpenCodeMockProviderConfigTests(unittest.TestCase):
    def test_mock_provider_uses_catalog_identity_and_registered_model(self):
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        provider = config["providers"]["openai"]
        model = provider["models"]["mock"]

        self.assertEqual(config["model"], "openai/mock")
        # canonical rewrites the runtime provider identity; the configured catalog identity must stay openai.
        self.assertNotIn("canonical", provider)
        self.assertEqual(provider["package"], "@opencode/ai/providers/openai-compatible")
        self.assertEqual(provider["settings"]["provider"], "openai")
        # Unauthenticated compatible endpoints must omit apiKey; OpenCode documents omission rather than false.
        self.assertNotIn("apiKey", provider["settings"])
        self.assertEqual(provider["settings"]["transport"], "http")
        self.assertEqual(model["modelID"], MODEL_ID)
        self.assertNotIn("body", model)

    def test_mock_provider_remains_loopback_only_and_tool_capable(self):
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        provider = config["providers"]["openai"]
        model = provider["models"]["mock"]

        self.assertEqual(provider["settings"]["baseURL"], "http://127.0.0.1:8765/v1")
        self.assertTrue(model["capabilities"]["tools"])
        self.assertEqual(model["capabilities"]["input"], ["text"])
        self.assertEqual(model["capabilities"]["output"], ["text"])
        self.assertEqual(
            config["policies"],
            [
                {"action": "provider.use", "resource": "*", "effect": "deny"},
                {"action": "provider.use", "resource": "openai", "effect": "allow"},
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
