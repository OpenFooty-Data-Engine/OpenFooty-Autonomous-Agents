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

    def test_override_cannot_introduce_unapproved_provider(self):
        with patch.dict(
            os.environ,
            {"OPENFOOTY_ENGINEERING_PROVIDER_ORDER": "gemini,groq"},
            clear=False,
        ):
            with self.assertRaisesRegex(ValueError, "unapproved provider"):
                providers_for_role("engineering")

    def test_default_role_order_is_unchanged_without_override(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                providers_for_role("engineering"),
                ("nvidia", "cloudflare", "gemini"),
            )


if __name__ == "__main__":
    unittest.main()
