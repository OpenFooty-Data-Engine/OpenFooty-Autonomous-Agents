import re
import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
OWNER_APPROVAL = "OPENFOOTY_HIGH_RISK_DEGRADED_INDEPENDENCE_APPROVED"
# A step header sits at six spaces. Anything deeper belongs to a script body,
# where a here-doc line could otherwise be mistaken for the next step.
STEP_HEADER = re.compile(r"^      - name:")
RUN_LINE = re.compile(r"^        run:")
# These modes read state and never review, so they cannot raise the code.
READ_ONLY_MODES = ("--check-activation", "--check-queued", "--check-repairs-queued")


def _steps(text: str) -> list[str]:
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


def _env_keys(step: str) -> set[str]:
    """Keys declared in the step's own env block, stopping at the run line."""
    keys: set[str] = set()
    inside = False
    for line in step.splitlines():
        if RUN_LINE.match(line):
            break
        if line.strip() == "env:":
            inside = True
            continue
        if inside:
            match = re.match(r"^          ([A-Za-z_][A-Za-z0-9_]*):", line)
            if match:
                keys.add(match.group(1))
            elif line.strip() and not line.startswith("          "):
                inside = False
    return keys


def _cycle_modes(step: str) -> list[str]:
    return [
        line.split("production_cycle", 1)[1].strip()
        for line in step.splitlines()
        if RUN_LINE.match(line) and "openfooty_agents.coordinator.production_cycle" in line
    ]


class AuditorWorkflowEnvironmentTests(unittest.TestCase):
    def test_every_reviewing_step_declares_the_owner_approval(self):
        # The auditor raises high_risk_independence_degraded when both high-risk
        # passes come from one provider, and only the owner's variable lifts it.
        # The variable must sit in the env of the step that reviews: a workflow
        # that declares it on a neighbouring step blocks every config change
        # with a failure the owner cannot clear from the repository settings.
        offenders = []
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for step in _steps(path.read_text()):
                modes = _cycle_modes(step)
                if not modes or any(mode in READ_ONLY_MODES for mode in modes):
                    continue
                if OWNER_APPROVAL not in _env_keys(step):
                    offenders.append(f"{path.name}: {step.splitlines()[0].strip()}")
        self.assertEqual(offenders, [])

    def test_read_only_modes_still_exist(self):
        # Guards the exemption above: if a mode string drifts, the read-only
        # steps silently become reviewing steps and the exemption stops applying.
        source = (Path(__file__).resolve().parents[1] / "openfooty_agents"
                  / "coordinator" / "production_cycle.py").read_text()
        for mode in READ_ONLY_MODES:
            self.assertIn(f'"{mode}"', source)
