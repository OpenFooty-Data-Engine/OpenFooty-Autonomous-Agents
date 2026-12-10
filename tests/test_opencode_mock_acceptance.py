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

    def test_tool_call_uses_openai_function_call_shape(self):
        call = _tool_call("edit", {"path": "app.py"}, "call-edit")
        self.assertEqual(call["type"], "function")
        self.assertEqual(call["function"]["name"], "edit")
        self.assertEqual(call["function"]["arguments"], '{"path":"app.py"}')


if __name__ == "__main__":
    unittest.main()
