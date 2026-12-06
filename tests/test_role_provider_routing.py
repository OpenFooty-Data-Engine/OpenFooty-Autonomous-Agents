import unittest

from openfooty_agents.contracts.role_contract import Role
from openfooty_agents.providers.role_routing import providers_for_role


class RoleProviderRoutingTests(unittest.TestCase):
    def test_engineering_uses_only_free_policy_provider_routes(self):
        providers = providers_for_role(Role.ENGINEERING)
        self.assertEqual(providers[:2], ("nvidia", "groq"))
        self.assertNotIn("kimi", providers)
        self.assertNotIn("deepseek", providers)
        self.assertNotIn("zai", providers)

    def test_evidence_review_prefers_gemini_with_free_policy_fallbacks(self):
        providers = providers_for_role(Role.EVIDENCE_REVIEW)
        self.assertEqual(providers[:2], ("gemini", "groq"))
        self.assertNotIn("kimi", providers)
        self.assertNotIn("deepseek", providers)

    def test_auditor_has_distinct_first_choice(self):
        self.assertEqual(providers_for_role(Role.AUDITOR)[:2], ("cloudflare", "gemini"))

    def test_unknown_role_fails_closed(self):
        with self.assertRaises(ValueError):
            providers_for_role("unknown")


if __name__ == "__main__":
    unittest.main()
