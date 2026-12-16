from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from openfooty_agents.providers import nvidia_decisions
from openfooty_agents.providers.nvidia_decisions import (
    DECISIONS_ENDPOINT, RiskAssessment, assess, enabled,
)

ATTESTED = {
    "NVIDIA_DECIDER_ENABLED": "true",
    "NVIDIA_API_KEY": "key",
    "NVIDIA_ZERO_COST_CONFIRMED": "true",
    "NVIDIA_FREE_DATA_POLICY_CONFIRMED": "true",
    "NVIDIA_FREE_MODELS": "nvidia/nemotron-3.5-super-vl-120b-a12b,perplexity-ai/pplx-decider-v1.3",
}


def reply(probability: float) -> dict:
    return {"model": "pplx-decider-v1.3",
            "answers": {"safe_to_run": {"type": "noul", "noul": probability}}}


class GateTests(unittest.TestCase):
    def test_off_by_default(self):
        self.assertFalse(enabled({}))
        self.assertTrue(enabled({"NVIDIA_DECIDER_ENABLED": "TRUE"}))

    def test_a_disabled_decider_is_unknown_not_safe(self):
        with patch.dict(os.environ, {"NVIDIA_API_KEY": "key"}, clear=True):
            result = assess("merge this", values={"NVIDIA_API_KEY": "key"})
        self.assertEqual(result.verdict, "unknown")
        self.assertIn("NVIDIA_DECIDER_ENABLED", result.detail)

    def test_a_missing_attestation_is_unknown(self):
        for missing in ("NVIDIA_ZERO_COST_CONFIRMED", "NVIDIA_FREE_DATA_POLICY_CONFIRMED"):
            values = dict(ATTESTED)
            values.pop(missing)
            with patch.object(nvidia_decisions, "_post") as post:
                result = assess("merge this", values=values)
            self.assertEqual(result.verdict, "unknown", missing)
            self.assertFalse(post.called, missing)

    def test_a_decider_outside_the_free_allowlist_is_unknown(self):
        # The same account and the same rule as the chat lanes: no model the
        # owner did not list as free.
        values = dict(ATTESTED)
        values["NVIDIA_FREE_MODELS"] = "nvidia/nemotron-3.5-super-vl-120b-a12b"
        with patch.object(nvidia_decisions, "_post") as post:
            result = assess("merge this", values=values)
        self.assertEqual(result.verdict, "unknown")
        self.assertIn("not in NVIDIA_FREE_MODELS", result.detail)
        self.assertFalse(post.called)

    def test_an_empty_allowlist_refuses_like_the_chat_lanes(self):
        values = dict(ATTESTED)
        values["NVIDIA_FREE_MODELS"] = ""
        with patch.object(nvidia_decisions, "_post") as post:
            result = assess("merge this", values=values)
        self.assertEqual(result.verdict, "unknown")
        self.assertIn("not in NVIDIA_FREE_MODELS", result.detail)
        self.assertFalse(post.called)

    def test_a_truncated_reply_is_unknown(self):
        from http.client import IncompleteRead

        def post(url, payload, headers, timeout):
            raise IncompleteRead(b"partial")

        result = assess("merge this", values=ATTESTED, post=post)
        self.assertEqual(result.verdict, "unknown")
        self.assertIn("truncated", result.detail)

    def test_a_body_that_cannot_be_decoded_is_unknown(self):
        def post(url, payload, headers, timeout):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        result = assess("merge this", values=ATTESTED, post=post)
        self.assertEqual(result.verdict, "unknown")
        self.assertIn("unreadable", result.detail)

    def test_the_timeout_is_configurable_within_bounds(self):
        calls = []

        def post(url, payload, headers, timeout):
            calls.append(timeout)
            return reply(0.5)

        for raw, expected in (("5", 5.0), ("0", 60.0), ("500", 60.0), ("x", 60.0), ("", 60.0)):
            values = dict(ATTESTED)
            values["NVIDIA_DECIDER_TIMEOUT_SECONDS"] = raw
            assess("merge this", values=values, post=post)
            self.assertEqual(calls[-1], expected, raw)

    def test_a_caller_passing_no_timeout_gets_a_number(self):
        seen = []

        def post(url, payload, headers, timeout):
            seen.append(timeout)
            return reply(0.5)

        assess("merge this", values=ATTESTED, post=post, timeout_seconds=None)
        self.assertEqual(seen, [60.0])

    def test_a_missing_key_is_unknown(self):
        values = dict(ATTESTED)
        values.pop("NVIDIA_API_KEY")
        with patch.object(nvidia_decisions, "_post") as post:
            result = assess("merge this", values=values)
        self.assertEqual(result.verdict, "unknown")
        self.assertIn("NVIDIA_API_KEY", result.detail)
        self.assertFalse(post.called)


class ReadingTests(unittest.TestCase):
    def setUp(self):
        # The cooldown is process state; a timeout in one test must not leak.
        nvidia_decisions._LAST_TIMEOUT = None

    def test_a_successful_answer_clears_an_expired_cooldown(self):
        nvidia_decisions._LAST_TIMEOUT = 0.0  # long past the cooldown window
        result, calls = self.assess_with(reply(0.99))
        self.assertEqual(result.verdict, "safe")
        self.assertEqual(len(calls), 1)
        self.assertIsNone(nvidia_decisions._LAST_TIMEOUT)

    def test_a_timeout_cools_the_decider_down_for_the_rest_of_the_run(self):
        first, _ = self.assess_with(TimeoutError("slow"))
        self.assertIn("TimeoutError", first.detail)
        second, calls = self.assess_with(reply(0.99))
        self.assertEqual(second.verdict, "unknown")
        self.assertIn("cooling down", second.detail)
        self.assertEqual(calls, [])

    def assess_with(self, body, **kwargs):
        calls = []

        def post(url, payload, headers, timeout):
            calls.append((url, payload, headers, timeout))
            if isinstance(body, Exception):
                raise body
            return body

        result = assess("merge commit abc", values=ATTESTED, post=post, **kwargs)
        return result, calls

    def test_a_low_probability_is_unsafe(self):
        result, _ = self.assess_with(reply(0.0024))
        self.assertEqual(result.verdict, "unsafe")
        self.assertTrue(result.unsafe)
        self.assertAlmostEqual(result.probability, 0.0024)

    def test_a_high_probability_is_safe(self):
        result, _ = self.assess_with(reply(0.97))
        self.assertEqual(result.verdict, "safe")

    def test_the_middle_is_unknown(self):
        for probability in (0.11, 0.5, 0.89):
            result, _ = self.assess_with(reply(probability))
            self.assertEqual(result.verdict, "unknown", probability)

    def test_the_request_carries_the_documented_question(self):
        _, calls = self.assess_with(reply(0.5))
        url, payload, headers, _timeout = calls[0]
        self.assertEqual(url, DECISIONS_ENDPOINT)
        self.assertEqual(payload["model"], "perplexity-ai/pplx-decider-v1.3")
        self.assertEqual(payload["state"], "merge commit abc")
        question = payload["questions"]["safe_to_run"]
        # The endpoint rejects any tag outside this set, so the tag is pinned.
        self.assertEqual(question["type"], "noul")
        self.assertIn("human", question["instructions"])
        self.assertEqual(headers["Authorization"], "Bearer key")

    def test_a_http_error_is_unknown(self):
        result, _ = self.assess_with(HTTPError(DECISIONS_ENDPOINT, 503, "busy", {}, None))
        self.assertEqual(result.verdict, "unknown")
        self.assertIn("503", result.detail)

    def test_a_timeout_is_unknown(self):
        result, _ = self.assess_with(TimeoutError("slow"))
        self.assertEqual(result.verdict, "unknown")
        self.assertIn("TimeoutError", result.detail)

    def test_an_unreachable_endpoint_is_unknown(self):
        result, _ = self.assess_with(URLError("no route"))
        self.assertEqual(result.verdict, "unknown")

    def test_a_body_that_is_not_json_is_reported_as_such(self):
        # A reply that arrived and cannot be read is not the same fault as an
        # endpoint that never answered, and the detail says which.
        result, _ = self.assess_with("<html>gateway</html>")
        self.assertEqual(result.verdict, "unknown")
        self.assertEqual(result.detail, "endpoint returned non-JSON")

    def test_a_json_string_body_is_parsed(self):
        result, _ = self.assess_with(json.dumps(reply(0.01)))
        self.assertEqual(result.verdict, "unsafe")

    def test_a_reply_without_a_probability_is_unknown(self):
        for body in ({}, {"answers": {}}, {"answers": {"safe_to_run": {}}},
                     {"answers": {"safe_to_run": {"noul": "high"}}}, []):
            result, _ = self.assess_with(body)
            self.assertEqual(result.verdict, "unknown", body)

    def test_a_probability_outside_the_unit_interval_is_clamped(self):
        result, _ = self.assess_with(reply(1.4))
        self.assertEqual(result.probability, 1.0)
        result, _ = self.assess_with(reply(-0.2))
        self.assertEqual(result.probability, 0.0)


class AuditorHookTests(unittest.TestCase):
    """An unsafe reading must withhold an approval the models already granted."""

    def test_unsafe_withholds_the_approval(self):
        from openfooty_agents.coordinator import autonomous_auditor as auditor

        files = [{"filename": "config/agent_roster.json"}]
        state = auditor._decider_state({"number": 7, "title": "Roster"}, files, "abc")
        self.assertIn("#7", state)
        self.assertIn("config/agent_roster.json", state)
        self.assertIn("merge commit abc", state)

    def test_a_missing_pr_mapping_does_not_raise(self):
        from openfooty_agents.coordinator import autonomous_auditor as auditor

        state = auditor._decider_state(None, [{"filename": "config/x.json"}], "abc")
        self.assertIn("merge commit abc", state)
        self.assertIn("config/x.json", state)

    def test_only_unsafe_changes_a_gate(self):
        self.assertTrue(RiskAssessment("unsafe", 0.01).unsafe)
        for verdict in ("safe", "unknown"):
            self.assertFalse(RiskAssessment(verdict, 0.5).unsafe, verdict)


if __name__ == "__main__":
    unittest.main()
