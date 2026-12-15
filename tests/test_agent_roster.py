import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "agent_roster.json"


class AgentRosterConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(CONFIG.read_text(encoding="utf-8"))

    def test_every_role_has_primary_and_fallback(self):
        agents = self.data["agents"]
        self.assertEqual(len(agents), 10)
        self.assertEqual(len({agent["id"] for agent in agents}), 10)
        for agent in agents:
            self.assertTrue(agent["primary"]["provider"])
            self.assertTrue(agent["primary"]["model_family"])
            self.assertTrue(agent["fallbacks"])

    def test_every_route_names_an_explicit_model(self):
        for agent in self.data["agents"]:
            self.assertTrue(agent["primary"].get("model_id"), agent["id"])
            for fallback in agent["fallbacks"]:
                self.assertTrue(fallback.get("model_id"), agent["id"])

    def test_auditor_reviews_with_the_reasoning_grade_models(self):
        agents = {agent["id"]: agent for agent in self.data["agents"]}
        auditor = agents["auditor"]
        self.assertEqual(auditor["primary"]["provider"], "cloudflare")
        self.assertEqual(auditor["primary"]["model_id"], "@cf/google/gemma-4-26b-a4b-it")
        self.assertEqual(auditor["fallbacks"][0]["provider"], "gemini")
        self.assertEqual(auditor["fallbacks"][0]["model_id"], "gemini-3.6-flash")
        self.assertEqual(auditor["risk_class"], "independent_review")

    def test_coding_roles_keep_the_coding_model_on_cloudflare(self):
        agents = {agent["id"]: agent for agent in self.data["agents"]}
        for role in ("engineering", "engineering2", "testing_recovery"):
            routes = [agents[role]["primary"], *agents[role]["fallbacks"]]
            cloudflare = [r for r in routes if r["provider"] == "cloudflare"]
            self.assertTrue(cloudflare, role)
            self.assertEqual(
                cloudflare[0]["model_id"], "@cf/zai-org/glm-4.7-flash", role,
            )

    def test_every_assigned_provider_is_declared(self):
        declared = set(self.data["providers"])
        for agent in self.data["agents"]:
            self.assertIn(agent["primary"]["provider"], declared)
            for fallback in agent["fallbacks"]:
                self.assertIn(fallback["provider"], declared)


    def test_assigned_routes_use_runtime_adapter_ids_and_no_disabled_provider(self):
        allowed = {"gemini", "cloudflare", "openrouter"}
        for agent in self.data["agents"]:
            self.assertIn(agent["primary"]["provider"], allowed)
            for fallback in agent["fallbacks"]:
                self.assertIn(fallback["provider"], allowed)
        for removed in ("groq", "mistral", "siliconflow", "requesty", "modelscope"):
            self.assertNotIn(removed, self.data["providers"])
        for name in ("openrouter", "runcrate", "ai_sdk"):
            provider = self.data["providers"][name]
            self.assertTrue(provider["enabled"], name)
            self.assertTrue(provider["free_tier_candidate"], name)
            self.assertTrue(provider["free_model_allowlist_env"].endswith("_FREE_MODELS"))
            self.assertEqual(
                provider["status"],
                "candidate_requires_free_model_allowlist_and_smoke_test",
            )
        self.assertFalse(self.data["providers"]["zai"]["enabled"])
        nvidia = self.data["providers"]["nvidia"]
        self.assertTrue(nvidia["enabled"])
        self.assertTrue(nvidia["free_tier_candidate"])
        self.assertEqual(nvidia["data_policy_confirmation_env"], "NVIDIA_FREE_DATA_POLICY_CONFIRMED")
        self.assertEqual(nvidia["status"], "candidate_for_account_smoke_test")
        cloudflare = self.data["providers"]["cloudflare"]
        model_ids = {model["model_id"] for model in cloudflare["free_models"]}
        self.assertIn("@cf/zai-org/glm-4.7-flash", model_ids)
        self.assertIn("@cf/google/gemma-4-26b-a4b-it", model_ids)
        self.assertEqual(cloudflare["free_allowance"]["neurons_per_day"], 10000)

    def test_openrouter_is_allocated_only_to_non_independent_review_seats(self):
        agents = {agent["id"]: agent for agent in self.data["agents"]}
        expected = {
            "coordinator": "nvidia/nemotron-3-ultra-550b-a55b:free",
            "engineering": "meta/muse-ember-1.1:free",
            "engineering2": "meta/muse-ember-1.1:free",
            "testing_recovery": "recursive/flint-v1.1:free",
            "research_docs": "nvidia/nemotron-3-ultra-550b-a55b:free",
        }
        for role, model in expected.items():
            routes = [route for route in agents[role]["fallbacks"] if route["provider"] == "openrouter"]
            self.assertEqual(len(routes), 1, role)
            self.assertEqual(routes[0]["model_id"], model, role)
        for role in ("auditor", "evidence_review", "data_completion"):
            self.assertFalse(
                any(route["provider"] == "openrouter"
                    for route in [agents[role]["primary"], *agents[role]["fallbacks"]]),
                role,
            )

    def test_data_completion_investigates_with_gemini_and_cannot_write_canonical_data(self):
        agents = {agent["id"]: agent for agent in self.data["agents"]}
        agent = agents["data_completion"]
        self.assertEqual(agent["primary"]["provider"], "gemini")
        self.assertEqual(agent["primary"]["model_id"], "gemini-3.8-flash")
        self.assertEqual(agent["risk_class"], "data_completion")
        self.assertIn("no_canonical_write_or_promotion", agent["write_access"])
        self.assertNotIn("propose_patch", " ".join(agent["responsibilities"]))

    def test_gemini_roles_do_not_advertise_nvidia_model_families(self):
        agents = {agent["id"]: agent for agent in self.data["agents"]}
        for role in ("engineering", "e2e_readiness"):
            self.assertEqual(agents[role]["primary"]["provider"], "gemini")
            self.assertEqual(agents[role]["primary"]["model_family"], "Gemini Flash")

    def test_live_api_is_optional_and_separate_from_code_generation(self):
        live = self.data["providers"]["gemini"]["live_api"]
        self.assertEqual(
            live["supported_models"],
            ["gemini-4-live", "gemini-3.8-live-extended-thinking", "gemini-3.8-live"],
        )
        self.assertIn("code-generation fallback", live["not_for"])
        self.assertIn("65,000 TPM", live["quota_policy"])

    def test_cost_policy_forbids_paid_fallbacks(self):
        policy = self.data["cost_policy"]
        self.assertTrue(policy["require_free_tier"])
        self.assertFalse(policy["paid_calls_allowed"])
        self.assertTrue(policy["never_store_credentials_in_repository"])

    def test_safety_and_quota_rules_are_present(self):
        rules = self.data["routing_rules"]
        self.assertEqual(rules["quota_exhausted"], "skip_provider_until_reset")
        self.assertEqual(rules["safety_refusal"], "terminal_no_provider_circumvention")


if __name__ == "__main__":
    unittest.main()
