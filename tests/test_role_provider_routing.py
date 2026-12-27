import unittest

from openfooty_agents.contracts.role_contract import Role
from openfooty_agents.providers.role_routing import providers_for_role


class RoleProviderRoutingTests(unittest.TestCase):
    def test_engineering_uses_only_free_policy_provider_routes(self):
        providers = providers_for_role(Role.ENGINEERING)
        self.assertEqual(providers[:2], ("gemini", "cloudflare"))
        self.assertNotIn("groq", providers)
        self.assertNotIn("kimi", providers)
        self.assertNotIn("deepseek", providers)
        self.assertNotIn("zai", providers)

    def test_evidence_review_prefers_cloudflare_with_gemini_fallback(self):
        providers = providers_for_role(Role.EVIDENCE_REVIEW)
        self.assertEqual(providers[:2], ("cloudflare", "gemini"))
        self.assertNotIn("groq", providers)
        self.assertNotIn("kimi", providers)
        self.assertNotIn("deepseek", providers)

    def test_auditor_has_distinct_first_choice(self):
        self.assertEqual(providers_for_role(Role.AUDITOR)[:2], ("cloudflare", "gemini"))

    def test_all_agent_seats_have_explicit_free_provider_order(self):
        expected = {
            Role.COORDINATOR: ("gemini", "cloudflare"),
            Role.ENGINEERING: ("gemini", "cloudflare"),
            Role.ENGINEERING2: ("gemini", "cloudflare"),
            Role.EVIDENCE_REVIEW: ("cloudflare", "gemini"),
            Role.AUDITOR: ("cloudflare", "gemini"),
            Role.TESTING_RECOVERY: ("cloudflare", "gemini"),
            Role.E2E_READINESS: ("gemini", "cloudflare"),
            Role.DATA_VALIDATION: ("cloudflare", "gemini"),
            Role.RESEARCH_DOCS: ("gemini", "cloudflare"),
            Role.DATA_COMPLETION: ("gemini", "cloudflare"),
        }
        for role, first_choices in expected.items():
            providers = providers_for_role(role)
            self.assertEqual(providers[:2], first_choices)
            self.assertEqual(len(providers), len(set(providers)))
            self.assertNotIn("groq", providers)
            # Verified routes come first; the free gateways trail as fallbacks.
            self.assertEqual(
                providers[-4:],
                ("nvidia", "openrouter", "runcrate", "ai_gateway"),
            )
            for disabled in ("kimi", "deepseek", "zai"):
                self.assertNotIn(disabled, providers)

    def test_free_provider_fallbacks_put_nvidia_first(self):
        from openfooty_agents.providers.role_routing import FREE_PROVIDER_FALLBACKS

        self.assertEqual(FREE_PROVIDER_FALLBACKS[0], "nvidia")
        self.assertNotIn("groq", FREE_PROVIDER_FALLBACKS)
        self.assertEqual(
            set(FREE_PROVIDER_FALLBACKS),
            {
                "nvidia", "gemini", "cloudflare",
                "openrouter", "runcrate", "ai_gateway",
            },
        )

    def test_controlled_override_may_prioritize_nvidia(self):
        import os
        from unittest.mock import patch

        with patch.dict(
            os.environ,
            {"OPENFOOTY_ENGINEERING_PROVIDER_ORDER": "nvidia,gemini"},
            clear=False,
        ):
            self.assertEqual(providers_for_role(Role.ENGINEERING), ("nvidia", "gemini"))

    def test_unknown_role_fails_closed(self):
        with self.assertRaises(ValueError):
            providers_for_role("unknown")


if __name__ == "__main__":
    unittest.main()
