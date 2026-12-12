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

    def test_permission_failure_skips_only_failed_provider(self):
        # NVIDIA hosted inference may return 410 when public endpoints are not provisioned.
        decision = choose_next(
            ("nvidia", "gemini", "cloudflare"), "nvidia",
            FailureKind.PERMISSION, 1,
        )
        self.assertEqual((decision.provider, decision.attempt), ("gemini", 1))
        self.assertFalse(decision.terminal)

    def test_permission_failure_does_not_reuse_an_attempted_fallback(self):
        decision = choose_next(
            ("nvidia", "gemini", "cloudflare"), "nvidia",
            FailureKind.PERMISSION, 1, attempts_by_provider={"gemini": 1},
        )
        self.assertEqual((decision.provider, decision.attempt), ("cloudflare", 1))

    def test_permission_failure_without_fallback_is_terminal(self):
        decision = choose_next(("nvidia",), "nvidia", FailureKind.PERMISSION, 1)
        self.assertTrue(decision.terminal)
        self.assertIsNone(decision.provider)

    def test_transient_failure_gets_one_bounded_retry_then_fallback(self):
        first = choose_next(("gemini", "cloudflare"), "gemini", "transient", 1)
        second = choose_next(("gemini", "cloudflare"), "gemini", "transient", 2)
        self.assertEqual((first.provider, first.attempt), ("gemini", 2))
        self.assertEqual((second.provider, second.attempt), ("cloudflare", 1))

    def test_cooldown_skips_to_next_explicit_provider(self):
        decision = choose_next(("gemini", "cloudflare"), "gemini", FailureKind.COOLDOWN, 1)
        self.assertEqual((decision.provider, decision.attempt), ("cloudflare", 1))
        self.assertFalse(decision.terminal)

    def test_cooldown_without_fallback_is_terminal_for_this_cycle(self):
        decision = choose_next(("gemini",), "gemini", FailureKind.COOLDOWN, 1)
        self.assertTrue(decision.terminal)
        self.assertIsNone(decision.provider)

    def test_refusal_is_terminal_and_never_routes_to_another_provider(self):
        decision = choose_next(("nvidia", "gemini"), "nvidia", "refusal", 1)
        self.assertTrue(decision.terminal)
        self.assertIsNone(decision.provider)

    def test_unknown_failure_requires_diagnosis(self):
        decision = choose_next(("a", "b"), "a", FailureKind.UNKNOWN, 1)
        self.assertTrue(decision.terminal)
        self.assertIsNone(decision.provider)

    def test_already_tried_fallback_is_not_selected(self):
        decision = choose_next(
            ("a", "b", "c"), "a", "quota_exhausted", 1,
            attempts_by_provider={"b": 1},
        )
        self.assertEqual(decision.provider, "c")

    def test_failure_classification_is_conservative(self):
        self.assertEqual(classify_failure(429), FailureKind.TRANSIENT)
        self.assertEqual(classify_failure(429, "daily quota exceeded"), FailureKind.QUOTA_EXHAUSTED)
        self.assertEqual(classify_failure(429, "You used your daily free allocation"), FailureKind.QUOTA_EXHAUSTED)
        self.assertEqual(classify_failure(429, "Capacity temporarily exceeded"), FailureKind.TRANSIENT)
        self.assertEqual(classify_failure(None, "too many requests"), FailureKind.TRANSIENT)
        self.assertEqual(classify_failure(503), FailureKind.TRANSIENT)
        self.assertEqual(classify_failure(403), FailureKind.PERMISSION)
        self.assertEqual(classify_failure(410), FailureKind.PERMISSION)
        self.assertEqual(classify_failure(404), FailureKind.CONFIGURATION)
        self.assertEqual(classify_failure(None, "invalid JSON"), FailureKind.INVALID_OUTPUT)
        self.assertEqual(classify_failure(None, "refusal: safety policy"), FailureKind.REFUSAL)
        self.assertEqual(classify_failure(418), FailureKind.UNKNOWN)


if __name__ == "__main__":
    unittest.main()


class StructuredCodePrecedenceTests(unittest.TestCase):
    """An explicit transport code must decide before message text."""

    def test_server_error_with_configuration_words_stays_transient(self):
        self.assertEqual(
            classify_failure(500, "invalid api key"),
            FailureKind.TRANSIENT,
        )

    def test_payment_required_is_a_quota_signal(self):
        self.assertEqual(classify_failure(402), FailureKind.QUOTA_EXHAUSTED)

    def test_burst_limit_with_quota_words_is_not_a_daily_exhaustion(self):
        # 503 is a burst/latency signal even when the text mentions quota.
        self.assertEqual(classify_failure(503, "quota temporarily exceeded"), FailureKind.TRANSIENT)

    def test_message_only_quota_still_classifies_as_quota(self):
        self.assertEqual(classify_failure(None, "daily quota reached"), FailureKind.QUOTA_EXHAUSTED)

    def test_unknown_status_and_text_stays_unknown(self):
        self.assertEqual(classify_failure(418, "i am a teapot"), FailureKind.UNKNOWN)


class AmbiguousFailureTests(unittest.TestCase):
    """Codes that carry two meanings are split by wording, and wording has an order."""

    def test_403_with_rate_limit_wording_is_retryable(self):
        self.assertEqual(
            classify_failure(403, "API rate limit exceeded for installation"),
            FailureKind.TRANSIENT,
        )
        decision = choose_next(("github",), "github", classify_failure(403, "rate limit exceeded"), 1)
        self.assertEqual(decision.provider, "github")
        self.assertEqual(decision.attempt, 2)

    def test_403_with_daily_quota_wording_skips_the_provider(self):
        self.assertEqual(
            classify_failure(403, "daily quota exceeded"),
            FailureKind.QUOTA_EXHAUSTED,
        )

    def test_403_without_wording_is_a_permission_failure(self):
        self.assertEqual(classify_failure(403, "Resource not accessible by integration"), FailureKind.PERMISSION)

    def test_400_with_schema_wording_gets_a_corrective_retry(self):
        self.assertEqual(
            classify_failure(400, "response failed schema validation"),
            FailureKind.INVALID_OUTPUT,
        )
        decision = choose_next(("gemini",), "gemini", classify_failure(400, "invalid JSON"), 1)
        self.assertEqual(decision.attempt, 2, "a malformed model answer is worth one correction")

    def test_400_without_schema_wording_is_configuration(self):
        self.assertEqual(classify_failure(400, "unsupported parameter"), FailureKind.CONFIGURATION)

    def test_400_with_safety_wording_is_a_refusal(self):
        self.assertEqual(classify_failure(400, "blocked by safety policy"), FailureKind.REFUSAL)

    def test_a_server_error_with_safety_wording_stays_transient(self):
        self.assertEqual(classify_failure(503, "blocked by safety"), FailureKind.TRANSIENT)

    def test_configuration_wording_outranks_transient_wording(self):
        self.assertEqual(
            classify_failure(None, "model not configured; service temporarily unavailable"),
            FailureKind.CONFIGURATION,
        )

    def test_quota_wording_outranks_permission_wording(self):
        self.assertEqual(
            classify_failure(None, "permission denied: daily free allocation exhausted"),
            FailureKind.QUOTA_EXHAUSTED,
        )

    def test_permission_wording_outranks_rate_limit_wording(self):
        self.assertEqual(
            classify_failure(None, "unauthorized: rate limit headers unavailable"),
            FailureKind.PERMISSION,
        )
