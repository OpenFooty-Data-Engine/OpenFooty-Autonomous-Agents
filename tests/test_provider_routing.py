import unittest

from openfooty_agents.providers.routing import (
    FailureKind, choose_next, classify_failure,
)


class ProviderRoutingTests(unittest.TestCase):
    def test_quota_exhaustion_skips_provider_without_retry(self):
        decision = choose_next(
            ("nvidia", "gemini", "cloudflare"), "nvidia",
            FailureKind.QUOTA_EXHAUSTED, 1,
        )
        self.assertEqual((decision.provider, decision.attempt), ("gemini", 1))
        self.assertFalse(decision.terminal)

    def test_transient_failure_gets_one_bounded_retry_then_fallback(self):
        first = choose_next(("gemini", "cloudflare"), "gemini", "transient", 1)
        second = choose_next(("gemini", "cloudflare"), "gemini", "transient", 2)
        self.assertEqual((first.provider, first.attempt), ("gemini", 2))
        self.assertEqual((second.provider, second.attempt), ("cloudflare", 1))

    def test_refusal_is_terminal_and_never_routes_to_another_provider(self):
        decision = choose_next(("nvidia", "gemini"), "nvidia", "refusal", 1)
        self.assertTrue(decision.terminal)
        self.assertIsNone(decision.provider)

    def test_permission_and_unknown_failures_require_diagnosis(self):
        for kind in (FailureKind.PERMISSION, FailureKind.UNKNOWN):
            decision = choose_next(("a", "b"), "a", kind, 1)
            self.assertTrue(decision.terminal)
            self.assertIsNone(decision.provider)

    def test_already_tried_fallback_is_not_selected(self):
        decision = choose_next(
            ("a", "b", "c"), "a", "quota_exhausted", 1,
            attempts_by_provider={"b": 1},
        )
        self.assertEqual(decision.provider, "c")

    def test_failure_classification_is_conservative(self):
        self.assertEqual(classify_failure(429), FailureKind.QUOTA_EXHAUSTED)
        self.assertEqual(classify_failure(503), FailureKind.TRANSIENT)
        self.assertEqual(classify_failure(403), FailureKind.PERMISSION)
        # NVIDIA hosted inference can return 410 when public API access is not provisioned.
        self.assertEqual(classify_failure(410), FailureKind.PERMISSION)
        self.assertEqual(classify_failure(404), FailureKind.CONFIGURATION)
        self.assertEqual(classify_failure(None, "invalid JSON"), FailureKind.INVALID_OUTPUT)
        self.assertEqual(classify_failure(None, "refusal: safety policy"), FailureKind.REFUSAL)
        self.assertEqual(classify_failure(418), FailureKind.UNKNOWN)


if __name__ == "__main__":
    unittest.main()
