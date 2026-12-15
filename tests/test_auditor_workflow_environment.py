import re
import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
OWNER_APPROVAL = "OPENFOOTY_HIGH_RISK_DEGRADED_INDEPENDENCE_APPROVED"
STEP_HEADER = re.compile(r"^\s*- name:")
RUN_LINE = re.compile(r"^\s*run:")


def _steps(text: str) -> list[str]:
    """Split a workflow into steps, each from its ``- name:`` header to the next one."""
    steps: list[str] = []
    current: list[str] = []
    for line in text.splitlines(keepends=True):
        if STEP_HEADER.match(line) and current:
            steps.append("".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        steps.append("".join(current))
    return steps


class AuditorWorkflowEnvironmentTests(unittest.TestCase):
    def test_every_auditor_step_can_read_the_owner_approval(self):
        # The auditor raises high_risk_independence_degraded when both high-risk
        # passes come from one provider, and only the owner's variable lifts it.
        # The variable must reach the step that runs the cycle: a workflow that
        # sets it on a neighbouring step blocks every config change with a
        # failure the owner cannot clear from the repository settings.
        offenders = []
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for step in _steps(path.read_text()):
                if not any(
                    RUN_LINE.match(line)
                    and "openfooty_agents.coordinator.production_cycle" in line
                    for line in step.splitlines()
                ):
                    continue
                if OWNER_APPROVAL not in step:
                    name = step.splitlines()[0].strip()
                    offenders.append(f"{path.name}: {name}")
        self.assertEqual(offenders, [])
