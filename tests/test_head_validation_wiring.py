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
    return bool(re.search(r"^\s+ref:\s*main\s*$", text, re.MULTILINE))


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

    def test_excluded_workflows_never_execute_the_pull_request_head(self):
        from openfooty_agents.coordinator.github_checks import PRODUCTION_LANE_WORKFLOWS

        for relative in sorted(PRODUCTION_LANE_WORKFLOWS):
            path = ROOT / relative
            self.assertTrue(path.exists(), f"{relative} is missing")
            text = path.read_text()
            validates_head = _triggers_on_pull_request(text) and not _pins_trusted_main(text)
            self.assertFalse(
                validates_head,
                f"{relative} runs the PR head, so its status does validate the change "
                "and must gate the merge instead of being excluded",
            )

    def test_every_pr_triggered_main_pinned_workflow_is_excluded(self):
        from openfooty_agents.coordinator.github_checks import PRODUCTION_LANE_WORKFLOWS

        runs_pr_events_but_tests_main = {
            f".github/workflows/{workflow}"
            for workflow, text in _workflows()
            if _triggers_on_pull_request(text) and _pins_trusted_main(text)
        }
        self.assertTrue(runs_pr_events_but_tests_main)
        self.assertEqual(
            runs_pr_events_but_tests_main - set(PRODUCTION_LANE_WORKFLOWS), set(),
            "a workflow that runs on PR events but checks out main cannot validate "
            "the PR, so it must be excluded from gating",
        )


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
