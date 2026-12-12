from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from openfooty_agents.providers.role_routing import providers_for_role


class RoleProviderOverrideTests(unittest.TestCase):
    def test_controlled_override_can_prioritize_gemini_with_cloudflare_fallback(self):
        with patch.dict(
            os.environ,
            {"OPENFOOTY_ENGINEERING_PROVIDER_ORDER": "gemini,cloudflare"},
            clear=False,
        ):
            self.assertEqual(
                providers_for_role("engineering"),
                ("gemini", "cloudflare"),
            )

    def test_verified_routes_precede_the_free_gateways(self):
        with patch.dict(os.environ, {}, clear=True):
            for role in (
                "coordinator", "engineering", "engineering2", "evidence_review",
                "auditor", "testing_recovery", "e2e_readiness", "data_validation",
                "research_docs",
            ):
                with self.subTest(role=role):
                    self.assertEqual(
                        providers_for_role(role)[-5:],
                        ("nvidia", "modelscope", "openrouter", "runcrate", "ai_sdk"),
                    )

    def test_override_cannot_introduce_unapproved_provider(self):
        for provider in ("groq", "deepseek", "zai"):
            with patch.dict(
                os.environ,
                {"OPENFOOTY_ENGINEERING_PROVIDER_ORDER": f"gemini,{provider}"},
                clear=False,
            ):
                with self.subTest(provider=provider), self.assertRaisesRegex(
                    ValueError, "unapproved provider"
                ):
                    providers_for_role("engineering")

    def test_default_engineering_order_prefers_verified_routes(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                providers_for_role("engineering"),
                (
                    "gemini", "cloudflare", "nvidia",
                    "modelscope", "openrouter", "runcrate", "ai_sdk",
                ),
            )


if __name__ == "__main__":
    unittest.main()
