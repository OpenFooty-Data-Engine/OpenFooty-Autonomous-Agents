"""The roster, the provider order and the Gemini task order must agree.

These three files used to drift: the roster made the auditor Gemini-primary
while ``role_routing`` made it Cloudflare-primary, and nothing failed. Each
test here pins one direction of that agreement.
"""
import json
import unittest
from pathlib import Path

from openfooty_agents.contracts.role_contract import Role
from openfooty_agents.coordinator.autonomous_auditor import _HIGH_RISK_LANES
from openfooty_agents.providers.gemini_model_router import TASK_MODEL_ORDER
from openfooty_agents.providers.model_allocation import (
    ROSTER_PATH,
    allocation_problems,
    role_model_order,
    role_model_overrides,
)
from openfooty_agents.providers.role_routing import providers_for_role


class ConfigurationConsistencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.roster = json.loads(Path(ROSTER_PATH).read_text(encoding="utf-8"))
        cls.agents = {agent["id"]: agent for agent in cls.roster["agents"]}

    def test_every_role_allocates_only_allowlisted_models(self):
        self.assertEqual(allocation_problems(), [])

    def test_roster_primary_provider_is_the_role_routing_first_choice(self):
        for role in Role:
            allocated = role_model_order(role)
            self.assertEqual(
                allocated[0][0], providers_for_role(role)[0],
                f"{role.value} roster primary disagrees with role_routing",
            )

    def test_roster_fallbacks_stay_inside_the_approved_provider_order(self):
        for role in Role:
            approved = set(providers_for_role(role))
            for provider, _model in role_model_order(role):
                self.assertIn(provider, approved, f"{role.value} uses unapproved {provider}")

    def test_every_allocated_gemini_model_is_a_known_router_model(self):
        known = {model for order in TASK_MODEL_ORDER.values() for model in order}
        for role in Role:
            for provider, model in role_model_order(role):
                if provider == "gemini":
                    self.assertIn(model, known, f"{role.value} allocates unknown {model}")

    def test_the_auditor_never_shares_the_engineering_primary_provider(self):
        auditor = providers_for_role(Role.AUDITOR)[0]
        for engineering_role in (Role.ENGINEERING, Role.ENGINEERING2):
            self.assertNotEqual(
                auditor, providers_for_role(engineering_role)[0],
                "independent review would be correlated with the author",
            )

    def test_high_risk_lanes_are_approved_for_the_auditor(self):
        approved = set(providers_for_role(Role.AUDITOR))
        self.assertTrue(set(_HIGH_RISK_LANES).issubset(approved))

    def test_the_auditor_review_model_differs_from_the_coding_model(self):
        auditor_models = set(role_model_overrides(Role.AUDITOR).values())
        coding_models = set(role_model_overrides(Role.ENGINEERING).values())
        self.assertFalse(auditor_models & coding_models)

    def test_an_unlisted_nvidia_model_cannot_be_allocated(self):
        from openfooty_agents.providers.model_allocation import AllocationError, _validate

        roster = json.loads(Path(ROSTER_PATH).read_text(encoding="utf-8"))
        with self.assertRaises(AllocationError):
            _validate(Role.ENGINEERING, "nvidia", "nvidia/nemotron-3.5-bolt-e4b", roster)
        _validate(Role.ENGINEERING, "nvidia", "thinkingmachines/inkling-2-mini", roster)

    def test_a_qualified_roster_status_cannot_be_allocated(self):
        from openfooty_agents.providers.model_allocation import AllocationError, _validate

        roster = json.loads(Path(ROSTER_PATH).read_text(encoding="utf-8"))
        for model in (
            "thinkingmachines/inkling-2-small",
            "minimaxai/minimax-m3.1-flash",
            "z-ai/glm-5.3-flash",
            "moonshotai/kimi-k3.1-pro",
        ):
            with self.assertRaises(AllocationError, msg=model):
                _validate(Role.ENGINEERING, "nvidia", model, roster)


if __name__ == "__main__":
    unittest.main()
