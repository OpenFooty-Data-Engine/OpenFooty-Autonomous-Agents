import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
OWNER_APPROVAL = "OPENFOOTY_HIGH_RISK_DEGRADED_INDEPENDENCE_APPROVED"


class AuditorWorkflowEnvironmentTests(unittest.TestCase):
    def test_every_workflow_that_runs_the_auditor_can_read_the_owner_approval(self):
        # The auditor raises high_risk_independence_degraded when both high-risk
        # passes come from one provider, and only the owner's variable lifts it.
        # A workflow that omits the variable blocks every config change with a
        # failure the owner cannot clear from the repository settings.
        offenders = [
            path.name
            for path in sorted(WORKFLOWS.glob("*.yml"))
            if "openfooty_agents.coordinator.production_cycle" in path.read_text()
            and OWNER_APPROVAL not in path.read_text()
        ]
        self.assertEqual(offenders, [])
