from __future__ import annotations

import json
from pathlib import Path
import unittest

from openfooty_agents.coordinator.production_cycle import (
    ProductionExecutor, RuntimeConfigurationError, load_runtime_policy,
    _build_reconnaissance_context,
)
from openfooty_agents.contracts.role_contract import ALLOWED_REPOSITORIES
from openfooty_agents.providers.routing import FailureKind


REPOSITORY = "OpenFooty-Data-Engine/football-prediction-app"


def policy():
    return {
        "auditor_logins": ["trusted-auditor"],
        "repositories": {
            REPOSITORY: {
                "required_checks": ["unit-tests", "offline-runtime-acceptance"],
                "trusted_test_commands": [["python", "-m", "unittest", "discover", "-s", "tests"]],
                "command_timeout_seconds": 300,
            },
        },
    }


class ProductionCycleConfigurationTests(unittest.TestCase):
    def test_accepts_owner_controlled_policy_for_approved_repository(self):
        parsed = load_runtime_policy(json.dumps(policy()))
        self.assertEqual(parsed["auditor_logins"], ["trusted-auditor"])
        self.assertIn(REPOSITORY, parsed["repositories"])

    def test_runtime_policy_example_covers_both_approved_targets(self):
        example = json.loads(
            Path("config/runtime_policy.example.json").read_text(encoding="utf-8")
        )
        deployed = json.loads(
            Path("config/runtime_policy.json").read_text(encoding="utf-8")
        )
        self.assertEqual(deployed, example)
        parsed = load_runtime_policy(json.dumps(example))
        self.assertEqual(parsed["auditor_logins"], ["jacksonader003-ship-it"])
        self.assertEqual(
            set(parsed["repositories"]),
            {
                "OpenFooty-Data-Engine/football-prediction-app",
                "OpenFooty-Data-Engine/OpenFooty-Data-Engine",
            },
        )
        app = parsed["repositories"]["OpenFooty-Data-Engine/football-prediction-app"]
        engine = parsed["repositories"]["OpenFooty-Data-Engine/OpenFooty-Data-Engine"]
        self.assertEqual(app["required_checks"], ["Python 3.11 checks"])
        self.assertEqual(engine["required_checks"], ["test"])
        for repository_policy in (app, engine):
            self.assertTrue(repository_policy["owner_signoff_required"])
            self.assertEqual(repository_policy["owner_logins"], ["jacksonader003-ship-it"])
        self.assertEqual(app["trusted_test_commands"][-1], ["python", "deployment_smoke_check.py"])
        self.assertEqual(engine["trusted_test_commands"][-1], ["python", "-m", "ruff", "check", "."])

    def test_rejects_unapproved_repository_and_missing_auditor(self):
        invalid_repo = policy()
        invalid_repo["repositories"]["attacker/private"] = invalid_repo["repositories"].pop(REPOSITORY)
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(invalid_repo))
        no_auditor = policy()
        no_auditor["auditor_logins"] = []
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(no_auditor))

    def test_rejects_empty_required_checks_or_test_commands(self):
        for field in ("required_checks", "trusted_test_commands"):
            invalid = policy()
            invalid["repositories"][REPOSITORY][field] = []
            with self.subTest(field=field), self.assertRaises(RuntimeConfigurationError):
                load_runtime_policy(json.dumps(invalid))

    def test_accepts_explicit_owner_signoff_policy(self):
        configured = policy()
        configured["repositories"][REPOSITORY]["owner_signoff_required"] = True
        configured["repositories"][REPOSITORY]["owner_logins"] = ["repository-owner"]
        parsed = load_runtime_policy(json.dumps(configured))
        self.assertTrue(parsed["repositories"][REPOSITORY]["owner_signoff_required"])

    def test_rejects_owner_signoff_without_owner_allowlist(self):
        configured = policy()
        configured["repositories"][REPOSITORY]["owner_signoff_required"] = True
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(configured))

    def test_production_dispatch_requires_explicit_owner_approval_interlock(self):
        coordinator = Path(".github/workflows/coordinator-cycle.yml").read_text(encoding="utf-8")
        monitor = Path(".github/workflows/agent-health-monitor.yml").read_text(encoding="utf-8")
        self.assertIn("vars.OPENFOOTY_PRODUCTION_DISPATCH_ENABLED == 'true'", coordinator)
        self.assertIn("vars.OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED == 'true'", coordinator)
        self.assertIn("vars.OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED != 'true'", monitor)

    def test_rejects_unsafe_timeout_and_malformed_policy(self):
        invalid = policy()
        invalid["repositories"][REPOSITORY]["command_timeout_seconds"] = True
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(invalid))
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy("{")

    def test_reconnaissance_context_is_bound_to_exact_scan_and_base(self):
        report = {
            "scan_id": "scan-123",
            "repository": REPOSITORY,
            "git": {"head_sha": "a" * 40},
            "top_level_entries": ["src", "tests"],
            "category_counts": {"source": 2, "tests": 1},
            "workflow_files": [".github/workflows/test.yml"],
            "test_paths": ["tests/test_parser.py"],
            "manifest_and_config_files": ["pyproject.toml"],
            "agent_instruction_files": ["AGENTS.md"],
            "safe_project_context": {
                "README.md": "Project overview",
                "AGENTS.md": "Local coding guidance",
                ".env": "must never appear",
            },
        }
        context = _build_reconnaissance_context(
            report, expected_scan_id="scan-123", expected_base_sha="a" * 40,
        )
        self.assertIn("Project overview", context)
        self.assertIn("Local coding guidance", context)
        self.assertNotIn("must never appear", context)
        with self.assertRaises(RuntimeConfigurationError):
            _build_reconnaissance_context(
                report, expected_scan_id="different-scan", expected_base_sha="a" * 40,
            )

    def test_missing_publisher_token_blocks_before_model_or_checkout(self):
        executor = ProductionExecutor(
            read_token="read-only-token",
            publisher_token="",
            runtime_policy="",
            image="openfooty-agent-executor:runtime",
        )
        result = executor(object())
        self.assertFalse(result.success)
        self.assertEqual(result.failure_kind, FailureKind.CONFIGURATION)


if __name__ == "__main__":
    unittest.main()
