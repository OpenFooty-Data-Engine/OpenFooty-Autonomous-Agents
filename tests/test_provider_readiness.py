import unittest

from openfooty_agents.providers.readiness import inspect_provider_readiness


class ProviderReadinessTests(unittest.TestCase):
    def test_missing_credentials_and_confirmation_disable_all_routes(self):
        result = inspect_provider_readiness({})
        self.assertEqual(result["ready_count"], 0)
        self.assertFalse(result["network_requests_made"])
        self.assertFalse(result["credentials_printed"])
        self.assertIn("GEMINI_ZERO_COST_CONFIRMED", result["providers"]["gemini"]["missing_or_unconfirmed"])

    def test_gemini_dynamic_model_allowlist_replaces_pinned_model_requirement(self):
        values = {
            "GEMINI_API_KEY": "secret-value",
            "GEMINI_FREE_MODELS": "gemini-3.8-flash,gemini-3.1-flash-lite",
            "GEMINI_ZERO_COST_CONFIRMED": "true",
        }
        result = inspect_provider_readiness(values)
        self.assertTrue(result["providers"]["gemini"]["ready"])
        self.assertNotIn("GEMINI_MODEL", result["providers"]["gemini"]["missing_or_unconfirmed"])
        self.assertNotIn("secret-value", str(result))

    def test_provider_requires_credentials_model_and_explicit_zero_cost_confirmation(self):
        values = {
            "GROQ_API_KEY": "secret-value",
            "GROQ_MODEL": "free-model",
        }
        self.assertFalse(inspect_provider_readiness(values)["providers"]["groq"]["ready"])
        values["GROQ_ZERO_COST_CONFIRMED"] = "true"
        result = inspect_provider_readiness(values)
        self.assertTrue(result["providers"]["groq"]["ready"])
        self.assertEqual(result["ready_providers"], ["groq"])
        self.assertNotIn("secret-value", str(result))

    def test_cloudflare_requires_account_id_too(self):
        values = {
            "CLOUDFLARE_API_TOKEN": "secret-value",
            "CLOUDFLARE_MODEL": "@cf/model",
            "CLOUDFLARE_ZERO_COST_CONFIRMED": "true",
        }
        result = inspect_provider_readiness(values)
        self.assertFalse(result["providers"]["cloudflare"]["ready"])
        self.assertIn("CLOUDFLARE_ACCOUNT_ID", result["providers"]["cloudflare"]["missing_or_unconfirmed"])

    def test_direct_paid_and_unverified_providers_are_always_disabled(self):
        values = {
            "KIMI_API_KEY": "secret", "KIMI_MODEL": "model",
            "DEEPSEEK_API_KEY": "secret", "DEEPSEEK_MODEL": "model",
            "ZAI_API_KEY": "secret", "ZAI_MODEL": "model",
        }
        result = inspect_provider_readiness(values)
        for name in ("kimi_direct", "deepseek_direct", "zai"):
            self.assertFalse(result["providers"][name]["ready"])


if __name__ == "__main__":
    unittest.main()
