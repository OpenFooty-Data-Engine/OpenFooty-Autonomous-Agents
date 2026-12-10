import json
import pathlib
import unittest

from scripts.opencode_mock_acceptance import CANARY, MODEL_ID, MockState, _phase, _tool_call


class OpenCodeMockAcceptanceTests(unittest.TestCase):
    def payload(self, tool_count=0):
        messages = [{"role": "user", "content": "Change VALUE from 1 to 2"}]
        for index in range(tool_count):
            messages.append({"role": "tool", "tool_call_id": f"call-{index}", "content": "ok"})
        return {
            "model": MODEL_ID,
            "messages": messages,
            "tools": [
                {"type": "function", "function": {"name": "read", "parameters": {}}},
                {"type": "function", "function": {"name": "edit", "parameters": {}}},
            ],
        }

    def headers(self, **values):
        class Headers(dict):
            def get(self, key, default=None):
                return super().get(key, default)
        return Headers(values)

    def test_scripted_sequence_is_read_then_edit_then_final(self):
        state = MockState()
        phases = []
        for count in range(3):
            status, result, phase = state.response(self.payload(count), self.headers())
            self.assertEqual(status, 200)
            phases.append(phase)
            if count == 0:
                self.assertEqual(result["tool_calls"][0]["function"]["name"], "read")
            elif count == 1:
                self.assertEqual(result["tool_calls"][0]["function"]["name"], "edit")
            else:
                self.assertIn("VALUE from 1 to 2", result["content"])
        self.assertEqual(phases, ["read", "edit", "final"])
        self.assertEqual(state.request_count, 3)

    def test_unexpected_tool_inventory_is_rejected(self):
        state = MockState()
        payload = self.payload()
        payload["tools"].append({"type": "function", "function": {"name": "shell", "parameters": {}}})
        status, result, phase = state.response(payload, self.headers())
        self.assertEqual(status, 400)
        self.assertEqual(phase, "rejected")
        self.assertEqual(result["error"]["message"], "mock_request_unexpected_tool_inventory")

    def test_synthetic_environment_canary_must_not_reach_provider(self):
        state = MockState()
        payload = self.payload()
        payload["messages"][0]["content"] = CANARY
        status, result, _ = state.response(payload, self.headers())
        self.assertEqual(status, 400)
        self.assertEqual(result["error"]["message"], "mock_request_environment_canary_leaked")

    def test_authentication_headers_are_rejected(self):
        state = MockState()
        status, result, _ = state.response(self.payload(), self.headers(Authorization="Bearer synthetic"))
        self.assertEqual(status, 400)
        self.assertEqual(result["error"]["message"], "mock_request_unexpected_auth_header")

    def test_phase_rejects_more_than_two_tool_results(self):
        with self.assertRaisesRegex(ValueError, "unexpected_turn_count"):
            _phase(self.payload(3))

    def test_mock_rejects_out_of_order_and_excess_requests(self):
        state = MockState()
        status, result, phase = state.response(self.payload(2), self.headers())
        self.assertEqual(status, 400)
        self.assertEqual(phase, "rejected")
        self.assertEqual(result["error"]["message"], "mock_request_sequence_invalid")
        self.assertEqual(state.request_count, 0)

        for count in range(3):
            status, _, phase = state.response(self.payload(count), self.headers())
            self.assertEqual(status, 200)
        status, result, phase = state.response(self.payload(0), self.headers())
        self.assertEqual(status, 400)
        self.assertEqual(phase, "rejected")
        self.assertEqual(result["error"]["message"], "mock_request_sequence_invalid")
        self.assertEqual(state.request_count, 3)

    def test_tool_call_uses_openai_function_call_shape(self):
        call = _tool_call("edit", {"path": "app.py"}, "call-edit")
        self.assertEqual(call["type"], "function")
        self.assertEqual(call["function"]["name"], "edit")
        self.assertEqual(call["function"]["arguments"], '{"path":"app.py"}')

    def test_system_config_allows_only_loopback_provider_and_workspace_read_edit(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        config = json.loads((root / ".github/opencode-mock-system-config.json").read_text())
        self.assertEqual(config["model"], "localmock/mock")
        self.assertEqual(config["providers"]["localmock"]["settings"]["baseURL"], "http://127.0.0.1:8765/v1")
        policies = {(item["action"], item["resource"], item["effect"]) for item in config["policies"]}
        self.assertIn(("provider.use", "*", "deny"), policies)
        self.assertIn(("provider.use", "localmock", "allow"), policies)
        self.assertIn(("tool.use", "*", "deny"), policies)
        self.assertIn(("tool.use", "read:/workspace/*", "allow"), policies)
        self.assertIn(("tool.use", "edit:/workspace/*", "allow"), policies)
        for action in ("mcp.use", "skill.use", "plugin.use", "websearch.use", "integration.connect", "integration.use"):
            self.assertIn((action, "*", "deny"), policies)

    def test_execution_workflow_is_manual_dual_confirmed_and_network_isolated(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        workflow = (root / ".github/workflows/opencode-mock-inference-acceptance.yml").read_text()
        triggers = workflow.split("permissions:", 1)[0]
        self.assertIn("workflow_dispatch:", triggers)
        self.assertNotIn("pull_request:", triggers)
        self.assertNotIn("schedule:", triggers)
        self.assertIn("confirm_mock_only", triggers)
        self.assertIn("confirm_no_provider_calls", triggers)
        self.assertIn("inputs.confirm_mock_only == true && inputs.confirm_no_provider_calls == true", workflow)
        self.assertIn("--network none", workflow)
        self.assertIn("--read-only", workflow)
        # Docker --mount accepts comma-separated key/value options; writable is
        # the default for bind mounts, so a bare ",rw" is invalid.
        self.assertIn('--mount "type=bind,src=${RUNNER_TEMP}/opencode-task,dst=/workspace"', workflow)
        self.assertNotIn('dst=/workspace,rw"', workflow)
        self.assertIn("--cap-drop ALL", workflow)
        self.assertIn("scripts/oci_to_docker_archive.py", workflow)
        self.assertIn("docker load --input", workflow)
        self.assertNotIn("\\${RUNNER_TEMP}", workflow)
        self.assertNotIn("secrets.", workflow)
        self.assertNotIn("GITHUB_TOKEN", workflow)


if __name__ == "__main__":
    unittest.main()
