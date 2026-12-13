import ast
import json
import unittest
from pathlib import Path

from openfooty_agents.contracts.role_contract import Action, Role, permits
from openfooty_agents.coordinator.executor import ProductionExecutor
from openfooty_agents.providers.gemini_model_router import LIVE_MODELS, TASK_MODEL_ORDER
from openfooty_agents.providers.role_routing import providers_for_role
from openfooty_agents.providers.routing import FailureKind


class CompletionSafetyTests(unittest.TestCase):
    def test_scheduled_roster_never_selects_a_live_model(self):
        roster = json.loads(Path("config/agent_roster.json").read_text(encoding="utf-8"))
        agent = next(item for item in roster["agents"] if item["id"] == "data_completion")
        self.assertNotIn(agent["primary"]["model_id"], LIVE_MODELS)
        for fallback in agent["fallbacks"]:
            self.assertNotIn(fallback["model_id"], LIVE_MODELS)

    def test_scheduled_completion_route_never_contains_a_live_model(self):
        self.assertFalse(set(TASK_MODEL_ORDER["completion_investigation"]) & LIVE_MODELS)
        self.assertNotIn("live_audio", providers_for_role(Role.DATA_COMPLETION))

    def test_data_completion_cannot_publish_approve_or_merge(self):
        for action in (
            Action.PROPOSE_PATCH, Action.PUBLISH_PR, Action.APPROVE_PR,
            Action.MERGE_PR, Action.MERGE_ELIGIBLE_PR, Action.CHANGE_CONTROL_PLANE,
        ):
            self.assertFalse(permits(Role.DATA_COMPLETION, action))

    def test_patch_executor_rejects_data_completion_before_credentials(self):
        executor = ProductionExecutor(
            read_token="read", publisher_token="", runtime_policy="{}", image="image",
        )
        task = type("Task", (), {"role": "data_completion", "repository": "owner/repo"})()
        outcome = executor(task)
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.failure_kind, FailureKind.PERMISSION)
        self.assertIn("scheduled investigation", outcome.message)

    def test_worker_has_no_git_subprocess_or_engine_import(self):
        source = Path("openfooty_agents/execution/completion_worker.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = {
            alias.name.split(".")[0]
            for node in ast.walk(tree) if isinstance(node, ast.Import)
            for alias in node.names
        }
        imported |= {
            (node.module or "").split(".")[0]
            for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        }
        self.assertNotIn("subprocess", imported)
        self.assertNotIn("git", imported)
        self.assertNotIn("openfooty", imported)

    def test_live_cli_is_absent_from_the_scheduled_routing(self):
        for relative in (
            "openfooty_agents/providers/role_routing.py",
            "openfooty_agents/providers/completion_route.py",
        ):
            source = Path(relative).read_text(encoding="utf-8")
            self.assertNotIn("completion_live_cli", source)
            self.assertNotIn("generate_live_text", source)


if __name__ == "__main__":
    unittest.main()
