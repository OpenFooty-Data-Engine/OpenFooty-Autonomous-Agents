"""Guards that every merge-gating check executes the pull request's own code.

GitHub attaches a workflow run's check suite to the SHA that triggered it. A
production-lane workflow triggered by a PR event therefore shows a tick on the
PR head while its job ran `main`. These tests keep that class of check out of
the gate, and keep the checks that do gate the merge pinned to the PR head.
"""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
POLICY = ROOT / "config" / "merge_policy.json"
REPOSITORY = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"


def _workflows() -> list[tuple[str, str]]:
    return [(path.name, path.read_text()) for path in sorted(WORKFLOWS.glob("*.yml"))]


def _triggers_on_pull_request(text: str) -> bool:
    head = text.split("jobs:", 1)[0]
    return bool(re.search(r"^\s{2}pull_request(_\w+)?:", head, re.MULTILINE))


def _pins_trusted_main(text: str) -> bool:
    """Use the gate's own rule so the test cannot drift from runtime behaviour."""
    from openfooty_agents.coordinator.github_checks import pins_trusted_ref

    return pins_trusted_ref(text)


def _declares_job(text: str, name: str) -> bool:
    return bool(
        re.search(rf"^\s{{2}}{re.escape(name)}:\s*$", text, re.MULTILINE)
        or re.search(rf"^\s{{4}}name:\s*{re.escape(name)}\s*$", text, re.MULTILINE)
    )


class RequiredCheckProvenanceTests(unittest.TestCase):
    def test_required_checks_are_produced_by_head_pinned_workflows(self):
        policy = json.loads(POLICY.read_text())
        required = policy["required_checks_by_repository"][REPOSITORY]
        self.assertTrue(required)
        for name in required:
            matches = [
                (workflow, text) for workflow, text in _workflows()
                if _declares_job(text, name)
            ]
            self.assertTrue(matches, f"no workflow produces required check {name}")
            head_pinned = [
                workflow for workflow, text in matches
                if _triggers_on_pull_request(text) and not _pins_trusted_main(text)
            ]
            self.assertTrue(
                head_pinned,
                f"required check {name} must run the pull request's code; "
                f"candidates: {[w for w, _ in matches]}",
            )

    def test_every_workflow_either_validates_the_head_or_is_excluded(self):
        from openfooty_agents.coordinator.github_checks import PRODUCTION_LANE_WORKFLOWS

        excluded = set(PRODUCTION_LANE_WORKFLOWS)
        for relative in sorted(excluded):
            self.assertTrue((ROOT / relative).exists(), f"{relative} is missing")

        offenders = []
        for workflow, text in _workflows():
            relative = f".github/workflows/{workflow}"
            validates_head = _triggers_on_pull_request(text) and not _pins_trusted_main(text)
            if relative in excluded:
                # An excluded workflow may never see the PR head; if it starts
                # to, its status is real evidence and must gate instead.
                if validates_head:
                    offenders.append(f"{relative} executes the PR head but is excluded")
            elif _triggers_on_pull_request(text) and _pins_trusted_main(text):
                # Runs on PR events yet checks out main: a tick that says
                # nothing about the change under review.
                offenders.append(f"{relative} runs on PR events but checks out main")
        self.assertEqual(offenders, [])


class WorkflowCommandContractTests(unittest.TestCase):
    def test_modules_invoked_by_workflows_are_importable(self):
        import importlib.util

        modules = set()
        for _, text in _workflows():
            modules.update(re.findall(r"python3? -m (openfooty_agents[\w.]*)", text))
        self.assertTrue(modules, "no coordinator modules referenced by workflows")
        missing = [
            module for module in sorted(modules)
            if importlib.util.find_spec(module) is None
        ]
        self.assertEqual(missing, [], f"workflows invoke missing modules: {missing}")


if __name__ == "__main__":
    unittest.main()
