import unittest

from openfooty_agents.contracts.role_contract import Role
from openfooty_agents.providers.role_routing import providers_for_role


class RoleProviderRoutingTests(unittest.TestCase):
    def test_engineering_prefers_deepseek_then_kimi(self):
        self.assertEqual(providers_for_role(Role.ENGINEERING)[:2], ("deepseek", "kimi"))

    def test_evidence_review_prefers_kimi(self):
        self.assertEqual(providers_for_role(Role.EVIDENCE_REVIEW)[:2], ("kimi", "gemini"))

    def test_auditor_has_independent_first_choice(self):
        self.assertEqual(providers_for_role(Role.AUDITOR)[:2], ("gemini", "kimi"))

    def test_unknown_role_fails_closed(self):
        with self.assertRaises(ValueError):
            providers_for_role("unknown")


if __name__ == "__main__":
    unittest.main()
