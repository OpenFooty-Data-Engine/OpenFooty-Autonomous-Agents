from __future__ import annotations

import json
import pathlib
import unittest

from scripts.opencode_mock_server import MODEL_ID


ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / ".github" / "opencode-mock-system-config.json"


class OpenCodeMockProviderConfigTests(unittest.TestCase):
    def test_mock_provider_registers_compatible_package_and_loopback_settings(self):
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(config["model"], "openai/openfooty-mock")
        self.assertEqual(set(config["providers"]), {"openai"})
        provider = config["providers"]["openai"]
        self.assertEqual(provider["package"], "@opencode/ai/providers/openai-compatible")
        self.assertEqual(provider["settings"]["baseURL"], "http://127.0.0.1:8765/v1")
        self.assertIs(provider["settings"]["apiKey"], False)
        self.assertEqual(set(provider["models"]), {"openfooty-mock"})
        model = provider["models"]["openfooty-mock"]

        # Provider runtime and endpoint belong to the provider definition;
        # modelID remains the upstream identifier sent to the local mock.
        self.assertEqual(model["modelID"], "gpt-5-nano")
        self.assertEqual(model["body"]["model"], MODEL_ID)
        self.assertNotIn("package", model)
        self.assertNotIn("settings", model)
        self.assertNotIn("headers", provider)
        self.assertNotIn("env", provider)
        self.assertNotIn("env", model)

    def test_mock_model_remains_loopback_only_and_tool_capable(self):
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        provider = config["providers"]["openai"]
        model = provider["models"]["openfooty-mock"]

        self.assertEqual(provider["settings"]["baseURL"], "http://127.0.0.1:8765/v1")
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
