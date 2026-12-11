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

    def test_openrouter_requires_key_model_and_explicit_zero_cost_attestation(self):
        values = {
            "OPENROUTER_API_KEY": "secret-value",
            "OPENROUTER_MODEL": "meta/muse-ember-1.1:free",
            "OPENROUTER_ZERO_COST_CONFIRMED": "true",
        }
        result = inspect_provider_readiness(values)
        self.assertTrue(result["providers"]["openrouter"]["ready"])
        self.assertNotIn("secret-value", str(result))
        self.assertFalse(result["account_entitlement_verified"])
        result = inspect_provider_readiness({**values, "OPENROUTER_ZERO_COST_CONFIRMED": "false"})
        self.assertFalse(result["providers"]["openrouter"]["ready"])

    def test_groq_is_not_a_supported_provider(self):
        result = inspect_provider_readiness({
            "GROQ_API_KEY": "secret-value",
            "GROQ_MODEL": "free-model",
            "GROQ_ZERO_COST_CONFIRMED": "true",
        })
        self.assertNotIn("groq", result["providers"])
        self.assertNotIn("groq", result["ready_providers"])

    def test_cloudflare_is_ready_only_with_all_four_explicit_settings(self):
        values = {
            "CLOUDFLARE_API_TOKEN": "secret-token",
            "CLOUDFLARE_ACCOUNT_ID": "account-id",
            "CLOUDFLARE_MODEL": "@cf/model",
            "CLOUDFLARE_ZERO_COST_CONFIRMED": "true",
        }
        result = inspect_provider_readiness(values)
        self.assertTrue(result["providers"]["cloudflare"]["ready"])
        self.assertEqual(result["providers"]["cloudflare"]["missing_or_unconfirmed"], [])
        self.assertNotIn("secret-token", str(result))
        self.assertNotIn("account-id", str(result))

    def test_cloudflare_requires_account_id_too(self):
        values = {
            "CLOUDFLARE_API_TOKEN": "secret-value",
            "CLOUDFLARE_MODEL": "@cf/model",
            "CLOUDFLARE_ZERO_COST_CONFIRMED": "true",
        }
        result = inspect_provider_readiness(values)
        self.assertFalse(result["providers"]["cloudflare"]["ready"])
        self.assertIn("CLOUDFLARE_ACCOUNT_ID", result["providers"]["cloudflare"]["missing_or_unconfirmed"])

    def test_nvidia_remains_disabled_even_when_environment_is_populated(self):
        result = inspect_provider_readiness({
            "NVIDIA_API_KEY": "secret-value",
            "NVIDIA_MODEL": "nemotron",
            "NVIDIA_ZERO_COST_CONFIRMED": "true",
        })
        self.assertFalse(result["providers"]["nvidia"]["ready"])
        self.assertIn("disabled_by_zero_cost_policy", result["providers"]["nvidia"]["missing_or_unconfirmed"])

    def test_readiness_does_not_claim_account_billing_or_entitlement_verification(self):
        result = inspect_provider_readiness({
            "GEMINI_API_KEY": "secret-value",
            "GEMINI_FREE_MODELS": "gemini-3.6-flash",
            "GEMINI_ZERO_COST_CONFIRMED": "true",
        })
        self.assertFalse(result["account_entitlement_verified"])
        self.assertFalse(result["paid_overage_state_verified"])
        self.assertIn("does not verify account entitlement", result["message"])
        self.assertNotIn("secret-value", str(result))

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
