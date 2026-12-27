"""The nightly matrix must test every configured model and claim nothing for the rest."""
import unittest

from openfooty_agents.providers.qualification import (
    capability_matrix,
    models_for_provider,
    qualification_pairs,
)

CONFIGURED = {
    "GEMINI_API_KEY": "k",
    "GEMINI_FREE_MODELS": "gemini-3.8-flash,gemini-3.6-flash",
    "GEMINI_ZERO_COST_CONFIRMED": "true",
    "CLOUDFLARE_API_TOKEN": "t",
    "CLOUDFLARE_ACCOUNT_ID": "acct",
    "CLOUDFLARE_MODEL": "@cf/zai-org/glm-4.7-flash",
    "CLOUDFLARE_ZERO_COST_CONFIRMED": "true",
}


class CapabilityMatrixTests(unittest.TestCase):
    def test_every_allowlisted_model_gets_its_own_job(self):
        models = [job["model"] for job in capability_matrix(CONFIGURED) if job["configured"]]
        self.assertIn("gemini-3.8-flash", models)
        self.assertIn("gemini-3.6-flash", models)
        self.assertIn("@cf/google/gemma-4-26b-a4b-it", models)
        self.assertIn("@cf/zai-org/glm-4.7-flash", models)

    def test_a_model_outside_the_allowlist_is_never_scheduled(self):
        env = dict(CONFIGURED, GEMINI_FREE_MODELS="gemini-3.8-flash")
        models = [job["model"] for job in capability_matrix(env)]
        self.assertNotIn("gemini-3.6-flash", models)

    def test_unconfigured_providers_are_skipped_not_qualified(self):
        jobs = {job["provider"]: job for job in capability_matrix(CONFIGURED)}
        for provider in ("nvidia", "kilo", "openrouter", "runcrate", "ai_gateway"):
            self.assertFalse(jobs[provider]["configured"], provider)
            self.assertEqual(jobs[provider]["model"], "")
            self.assertIn(jobs[provider]["reason"], {"not_configured", "no_zero_cost_models"})

    def test_an_allowlist_is_part_of_being_configured(self):
        # Readiness already requires the model allowlist, so a provider without
        # one is not configured at all: it can never be reported as qualified.
        env = {k: v for k, v in CONFIGURED.items() if k != "GEMINI_FREE_MODELS"}
        entry = next(p for p in qualification_pairs(env) if p["provider"] == "gemini")
        self.assertFalse(entry["configured"])
        self.assertEqual(entry["models"], [])
        self.assertEqual(entry["reason"], "not_configured")

    def test_cloudflare_models_come_from_the_roster_allowlist(self):
        models = models_for_provider("cloudflare", environ={})
        self.assertEqual(
            set(models), {"@cf/zai-org/glm-4.7-flash", "@cf/google/gemma-4-26b-a4b-it"},
        )


if __name__ == "__main__":
    unittest.main()
