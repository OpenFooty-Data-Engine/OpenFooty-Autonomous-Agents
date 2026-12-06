import unittest
from openfooty_agents.recovery.structured_output import recover_structured_output


class InvalidResponse(ValueError):
    pass


class StructuredOutputRecoveryTests(unittest.TestCase):
    def test_retries_once_with_a_distinct_payload_after_schema_failure(self):
        payload = {"messages": [{"role": "user", "content": "Make a patch"}]}
        calls = []
        valid = {"summary": "ok", "changes": []}

        def invoke(value):
            calls.append(value)
            return {"raw": "bad"} if len(calls) == 1 else valid

        def accept(value):
            if value.get("raw") == "bad":
                raise InvalidResponse("bad JSON")
            return value

        result = recover_structured_output(invoke, payload, accept, InvalidResponse, "test")
        self.assertEqual(result, valid)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0], calls[1])
        self.assertEqual(payload["messages"][0]["content"], "Make a patch")

    def test_does_not_retry_refusal_or_safety_failure(self):
        for message in ("refusal", "safety policy blocked the response"):
            calls = []
            def invoke(payload):
                calls.append(payload)
                return {}
            def accept(value):
                raise InvalidResponse(message)
            with self.assertRaises(InvalidResponse):
                recover_structured_output(
                    invoke, {"messages": [{"role": "user", "content": "task"}]},
                    accept, InvalidResponse, "test",
                )
            self.assertEqual(len(calls), 1)

    def test_second_invalid_response_is_terminal(self):
        calls = []
        def invoke(payload):
            calls.append(payload)
            return {}
        def accept(value):
            raise InvalidResponse("still invalid")
        with self.assertRaises(InvalidResponse):
            recover_structured_output(
                invoke, {"messages": [{"role": "user", "content": "task"}]},
                accept, InvalidResponse, "test",
            )
        self.assertEqual(len(calls), 2)

    def test_missing_user_message_does_not_retry(self):
        calls = []
        def invoke(payload):
            calls.append(payload)
            return {}
        def accept(value):
            raise InvalidResponse("bad schema")
        with self.assertRaises(InvalidResponse):
            recover_structured_output(invoke, {"messages": []}, accept, InvalidResponse, "test")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
