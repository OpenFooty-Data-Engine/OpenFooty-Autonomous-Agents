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

    def test_nvidia_is_dormant_for_every_role(self):
        with patch.dict(os.environ, {}, clear=True):
            for role in (
                "coordinator", "engineering", "evidence_review", "auditor",
                "testing_recovery", "e2e_readiness", "data_validation", "research_docs",
            ):
                with self.subTest(role=role):
                    self.assertNotIn("nvidia", providers_for_role(role))

    def test_override_cannot_introduce_unapproved_provider(self):
        for provider in ("groq", "nvidia", "deepseek"):
            with patch.dict(
                os.environ,
                {"OPENFOOTY_ENGINEERING_PROVIDER_ORDER": f"gemini,{provider}"},
                clear=False,
            ):
                with self.subTest(provider=provider), self.assertRaisesRegex(
                    ValueError, "unapproved provider"
                ):
                    providers_for_role("engineering")

    def test_default_engineering_order_is_gemini_then_cloudflare(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                providers_for_role("engineering"),
                ("gemini", "cloudflare"),
            )


if __name__ == "__main__":
    unittest.main()
