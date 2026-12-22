from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from openfooty_agents.coordinator.github_merge_runtime import PublisherGitHubAPI
from openfooty_agents.coordinator.production_cycle import (
    ProductionExecutor, RuntimeConfigurationError, load_runtime_policy,
    execution_targets, _build_reconnaissance_context, _summarize_task_outcome,
    _isolated_execution_diagnostic, _patch_repair_feedback,
    _validate_acceptance_contract,
    select_sandbox_settled_tasks, select_merge_reconciliation_candidates, load_review_queue_with_retry,
    _run_guarded_merge_reconciliation, _register_external_review_candidates,
    _summarize_coordinator_outcome, _configure_publisher_identity, main,
    _append_external_review_candidate, _safe_reconciliation_exception_reason,
    _is_transient_auditor_failure, _safe_auditor_provider_failure_code,
    _safe_runtime_configuration_reason, _record_checkout_failure,
    _report_completed_task_outcomes,

    _produced_task_criteria,
)
from openfooty_agents.contracts.role_contract import ALLOWED_REPOSITORIES, REVIEW_ONLY_REPOSITORIES
from openfooty_agents.coordinator.github_request_governor import GitHubRequestGovernor
from openfooty_agents.coordinator.acceptance import (
    load_acceptance_contracts, select_acceptance_contract,
)
from openfooty_agents.providers.routing import FailureKind


REPOSITORY = "OpenFooty-Data-Engine/football-prediction-app"


def policy():
    return {
        "trusted_submitter_logins": ["jacksonader003-ship-it"],
        "auditor_logins": ["trusted-auditor"],
        "repositories": {
            REPOSITORY: {
                "required_checks": ["unit-tests", "offline-runtime-acceptance"],
                "trusted_test_commands": [["python", "-m", "unittest", "discover", "-s", "tests"]],
                "command_timeout_seconds": 300,
            },
        },
    }


def make_verified_publisher_api(state=None):
    from unittest.mock import Mock
    api = Mock(spec=PublisherGitHubAPI)
    api.active_login = "jacksonader003-ship-it"
    api.get.return_value = state or {
        "state": "open", "merged": False, "draft": False, "base": {"ref": "main"},
    }
    api.pages.return_value = []
    return api


class ProductionCycleConfigurationTests(unittest.TestCase):
    def test_transient_auditor_failures_are_deferred_but_other_failures_are_not(self):
        self.assertTrue(_is_transient_auditor_failure(
            "auditor_provider_unavailable_gemini_transient"
        ))
        self.assertTrue(_is_transient_auditor_failure(
            "auditor_model_unavailable_cloudflare_transient_gemini_permission_403"
        ))
        self.assertFalse(_is_transient_auditor_failure(
            "auditor_provider_unavailable_gemini_permission_403"
        ))
        self.assertFalse(_is_transient_auditor_failure(
            "auditor_provider_unavailable_gemini_quota_exhausted_429"
        ))

    def test_merge_reconciliation_error_keeps_fixed_messages_and_drops_response_text(self):
        from openfooty_agents.coordinator.production_cycle import _safe_merge_reconciliation_error

        self.assertEqual(
            _safe_merge_reconciliation_error(RuntimeError("github_api_transport_error")),
            "RuntimeError_github_api_transport_error",
        )
        self.assertEqual(
            _safe_merge_reconciliation_error(RuntimeError(
                "A unique awaiting-review task-ledger checkpoint is required"
            )),
            "RuntimeError_A_unique_awaiting_review_task_ledger_checkpoint_is_required",
        )
        for hostile in (
            "HTTP 502 from https://api.github.com/repos/x/y: rate_limit_remaining=0",
            "token=abc123",
            "Validation Failed: {\"message\": \"Not Found\"}",
        ):
            with self.subTest(hostile=hostile):
                self.assertEqual(_safe_merge_reconciliation_error(RuntimeError(hostile)), "RuntimeError")

    def test_safe_auditor_failure_code_preserves_provider_and_category_only(self):
        self.assertEqual(
            _safe_auditor_provider_failure_code(
                "auditor_provider_unavailable_gemini_transient_503"
            ),
            "gemini_transient_503",
        )
        self.assertEqual(
            _safe_auditor_provider_failure_code(
                "auditor_provider_unavailable_cloudflare_quota_exhausted_429"
            ),
            "cloudflare_quota_exhausted_429",
        )
        self.assertEqual(
            _safe_auditor_provider_failure_code(
                "auditor_provider_unavailable_gemini_live_transient"
            ),
            "gemini_live_transient",
        )

    def test_safe_auditor_failure_code_keeps_the_lane_that_reported_another_provider(self):
        self.assertEqual(
            _safe_auditor_provider_failure_code(
                "auditor_provider_unavailable_gemini_transient_503_nvidia_via_gemini_transient"
            ),
            "gemini_transient_503_nvidia_via_gemini_transient",
        )
        self.assertEqual(
            _safe_auditor_provider_failure_code(
                "auditor_provider_unavailable_nvidia_transient_503"
            ),
            "nvidia_transient_503",
        )

    def test_safe_auditor_failure_code_rejects_untrusted_or_unrecognized_text(self):
        for detail in (
            "auditor_provider_unavailable_gemini_transient_secret=token",
            "auditor_provider_unavailable_unknown_transient",
            "auditor_provider_unavailable_unknown_via_gemini_transient",
            "provider timeout: api_key=secret",
            "auditor_model_unavailable_gemini_transient",
        ):
            with self.subTest(detail=detail):
                self.assertEqual(_safe_auditor_provider_failure_code(detail), "")


    def test_sandbox_preflight_scope_excludes_control_plane_review_tasks(self):
        from types import SimpleNamespace

        sandbox = "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"
        control_plane = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        tasks = (
            SimpleNamespace(task_id="issue-138", repository=sandbox),
            SimpleNamespace(task_id="external-pr-review-155", repository=control_plane),
            SimpleNamespace(task_id="external-pr-review-162", repository=control_plane),
        )
        selected = select_sandbox_settled_tasks(tasks, sandbox)
        self.assertEqual([task.task_id for task in selected], ["issue-138"])

    def test_merge_reconciliation_filters_merged_history_but_keeps_approved_open_prs(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus

        def task(task_id, status, pull_request, priority):
            checkpoint = encode_review_checkpoint(ReviewCheckpoint(
                repository=REPOSITORY, pull_request=pull_request,
                tested_base_sha="a" * 40, tested_tree_sha="b" * 40,
                required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
            ))
            return SimpleNamespace(
                task_id=task_id, status=status, checkpoint=checkpoint, priority=priority,
            )

        tasks = (
            task("old-merged-history", TaskStatus.COMPLETED, 100, 1),
            task("approved-but-open", TaskStatus.COMPLETED, 370, 1),
            task("new-high-priority-review", TaskStatus.AWAITING_REVIEW, 372, 2),
            task("not-intake-eligible", TaskStatus.AWAITING_REVIEW, 371, 99),
            task("blocked-history", TaskStatus.BLOCKED, 373, 99),
        )
        eligible_open_prs = {(REPOSITORY, 370), (REPOSITORY, 372)}

        selected = select_merge_reconciliation_candidates(tasks, eligible_open_prs)
        self.assertEqual(
            [task.task_id for task in selected],
            ["new-high-priority-review", "approved-but-open"],
        )

    def test_review_queue_retries_fresh_ledger_reads_after_registration(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus
        from openfooty_agents.coordinator.ledger import LedgerSnapshot

        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=REPOSITORY, pull_request=386,
            tested_base_sha="a" * 40, tested_tree_sha="b" * 40,
            required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
        ))
        task = SimpleNamespace(task_id="external-pr-review-386", status=TaskStatus.AWAITING_REVIEW, checkpoint=checkpoint, priority=1)
        store = Mock()
        store.load.side_effect = [
            SimpleNamespace(snapshot=LedgerSnapshot((), ())),
            SimpleNamespace(snapshot=LedgerSnapshot((task,), ())),
        ]
        with patch("openfooty_agents.coordinator.production_cycle.time.sleep") as sleep:
            snapshot, candidates = load_review_queue_with_retry(store, {(REPOSITORY, 386)}, max_attempts=3, delay_seconds=0.1)
        self.assertEqual([item.task_id for item in candidates], ["external-pr-review-386"])
        self.assertEqual(snapshot.tasks, (task,))
        self.assertEqual(store.load.call_count, 2)
        sleep.assert_called_once_with(0.1)

    def test_review_queue_retry_is_bounded_and_never_invents_candidates(self):
        from unittest.mock import Mock, patch
        from openfooty_agents.coordinator.ledger import LedgerSnapshot

        store = Mock()
        store.load.return_value.snapshot = LedgerSnapshot((), ())
        with patch("openfooty_agents.coordinator.production_cycle.time.sleep") as sleep:
            snapshot, candidates = load_review_queue_with_retry(store, {(REPOSITORY, 386)}, max_attempts=3, delay_seconds=0.05)
        self.assertEqual(snapshot.tasks, ())
        self.assertEqual(candidates, ())
        self.assertEqual(store.load.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
    def test_publisher_identity_is_verified_and_bound_for_auditor_exclusions(self):
        from unittest.mock import Mock, patch

        with (
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api,
            patch.dict("os.environ", {"OPENFOOTY_EXPECTED_PUBLISHER_LOGIN": "jacksonader003-ship-it"}),
        ):
            api.return_value.get.return_value = {"login": "jacksonader003-ship-it"}
            login = _configure_publisher_identity("publisher-token")
            self.assertEqual(login, "jacksonader003-ship-it")
            self.assertEqual(
                __import__("os").environ["OPENFOOTY_TASK_EXECUTOR_LOGIN"],
                "jacksonader003-ship-it",
            )
            api.assert_called_once_with("publisher-token")
            api.return_value.get.assert_called_once_with("/user")

    def test_publisher_identity_accepts_verified_secondary_only_after_rate_limit_failover(self):
        from unittest.mock import patch
        with (
            patch("openfooty_agents.coordinator.production_cycle.PublisherGitHubAPI") as api,
            patch.dict("os.environ", {
                "OPENFOOTY_EXPECTED_PUBLISHER_LOGIN": "jacksonader003-ship-it",
                "OPENFOOTY_EXPECTED_SECONDARY_PUBLISHER_LOGIN": "Cyber-Ghorst",
            }),
        ):
            api.return_value.verify_identity.return_value = "Cyber-Ghorst"
            api.return_value.fallback_used = True
            login = _configure_publisher_identity("primary-token", "secondary-token")
            self.assertEqual(login, "Cyber-Ghorst")
            self.assertEqual(__import__("os").environ["OPENFOOTY_TASK_EXECUTOR_LOGIN"], "Cyber-Ghorst")
            api.assert_called_once()
    def test_publisher_identity_rejects_mismatch_and_missing_identity(self):
        from unittest.mock import patch

        with (
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api,
            patch.dict("os.environ", {"OPENFOOTY_EXPECTED_PUBLISHER_LOGIN": "Cyber-Ghorst"}),
        ):
            api.return_value.get.return_value = {"login": "jacksonader003-ship-it"}
            with self.assertRaises(RuntimeConfigurationError):
                _configure_publisher_identity("publisher-token")
        with patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api:
            api.return_value.get.return_value = {}
            with self.assertRaises(RuntimeConfigurationError):
                _configure_publisher_identity("publisher-token")

    def test_publisher_identity_requires_a_credential(self):
        with self.assertRaises(RuntimeConfigurationError):
            _configure_publisher_identity("")


    def test_accepts_owner_controlled_policy_for_approved_repository(self):
        parsed = load_runtime_policy(json.dumps(policy()))
        self.assertEqual(parsed["trusted_submitter_logins"], ["jacksonader003-ship-it"])
        self.assertEqual(parsed["auditor_logins"], ["trusted-auditor"])
        self.assertIn(REPOSITORY, parsed["repositories"])

    def test_accepts_any_organization_repository_with_reviewed_policy(self):
        raw = policy()
        repository = "OpenFooty-Data-Engine/new-repository"
        raw["repositories"][repository] = dict(raw["repositories"][REPOSITORY])
        raw["repositories"][repository]["allowed_paths"] = ["tests/test_new.py"]
        raw["execution_targets"] = [repository]
        parsed = load_runtime_policy(json.dumps(raw))
        self.assertIn(repository, parsed["repositories"])
        self.assertEqual(parsed["execution_targets"], [repository])

    def test_runtime_policy_example_covers_approved_targets(self):
        example = json.loads(
            Path("config/runtime_policy.example.json").read_text(encoding="utf-8")
        )
        deployed = json.loads(
            Path("config/runtime_policy.json").read_text(encoding="utf-8")
        )
        self.assertEqual(deployed, example)
        parsed = load_runtime_policy(json.dumps(example))
        self.assertEqual(parsed["auditor_logins"], ["CyGhJa002"])
        sandbox_name = "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"
        engine_name = "OpenFooty-Data-Engine/OpenFooty-Data-Engine"
        actions_name = "OpenFooty-Data-Engine/OpenFooty-Agent-Actions"
        self.assertEqual(
            set(parsed["repositories"]), {sandbox_name, engine_name, actions_name},
        )
        sandbox = parsed["repositories"][sandbox_name]
        engine = parsed["repositories"][engine_name]
        actions = parsed["repositories"][actions_name]
        self.assertEqual(engine["required_checks"], ["test"])
        self.assertEqual(
            engine["trusted_test_commands"],
            [["python", "-m", "pytest", "-q"], ["python", "-m", "ruff", "check", "."]],
        )
        self.assertEqual(engine["command_timeout_seconds"], 600)
        self.assertFalse(engine["owner_signoff_required"])
        self.assertEqual(engine["owner_logins"], [])
        self.assertEqual(sandbox["required_checks"], ["sandbox-tests"])
        self.assertEqual(
            sandbox["trusted_test_commands"],
            [["python", "-m", "unittest", "discover", "-s", "tests", "-v"]],
        )
        self.assertFalse(sandbox["owner_signoff_required"])
        self.assertEqual(sandbox["owner_logins"], [])
        self.assertEqual(
            parsed["execution_targets"],
            [
                "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox",
                "OpenFooty-Data-Engine/OpenFooty-Data-Engine",
                "OpenFooty-Data-Engine/OpenFooty-Agent-Actions",
            ],
        )
        self.assertEqual(sandbox["allowed_paths"], ["tests/test_agent_sandbox.py"])
        self.assertEqual(actions["required_checks"], ["test"])
        self.assertEqual(actions["allowed_paths"], ["tests/test_actions.py"])

    def test_execution_targets_are_owner_controlled_and_bounded(self):
        raw = Path("config/runtime_policy.json").read_text(encoding="utf-8")
        sandbox = "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"
        engine = "OpenFooty-Data-Engine/OpenFooty-Data-Engine"
        actions = "OpenFooty-Data-Engine/OpenFooty-Agent-Actions"
        self.assertEqual(
            execution_targets(load_runtime_policy(raw)), (sandbox, engine, actions),
        )

        expanded = json.loads(raw)
        expanded["repositories"][REPOSITORY] = policy()["repositories"][REPOSITORY]
        expanded["execution_targets"] = [REPOSITORY]
        self.assertEqual(
            execution_targets(load_runtime_policy(json.dumps(expanded))), (REPOSITORY,),
        )

        missing = json.loads(raw)
        missing["execution_targets"] = ["OpenFooty-Data-Engine/not-configured"]
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(missing))

        unapproved = json.loads(raw)
        unapproved["repositories"]["attacker/example"] = policy()["repositories"][REPOSITORY]
        unapproved["execution_targets"] = ["attacker/example"]
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(unapproved))

        multi = json.loads(raw)
        multi["repositories"][REPOSITORY] = policy()["repositories"][REPOSITORY]
        multi.pop("execution_targets")
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(multi))

        control_plane = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        review_only = json.loads(raw)
        review_only["repositories"][control_plane] = policy()["repositories"][REPOSITORY]
        review_only["execution_targets"] = [control_plane]
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(review_only))

        bad_paths = policy()
        bad_paths["repositories"][REPOSITORY]["allowed_paths"] = ["../escape.py"]
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(bad_paths))

    def test_rejects_unapproved_repository_and_missing_auditor(self):
        invalid_repo = policy()
        invalid_repo["repositories"]["attacker/private"] = invalid_repo["repositories"].pop(REPOSITORY)
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(invalid_repo))
        no_submitter = policy()
        no_submitter["trusted_submitter_logins"] = []
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(no_submitter))
        no_auditor = policy()
        no_auditor["auditor_logins"] = []
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(no_auditor))

    def test_review_only_repository_has_no_execution_profile(self):
        control_plane = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        self.assertEqual(REVIEW_ONLY_REPOSITORIES, frozenset({control_plane}))
        self.assertTrue(REVIEW_ONLY_REPOSITORIES.issubset(ALLOWED_REPOSITORIES))
        self.assertNotIn(control_plane, policy()["repositories"])

        invalid = policy()
        invalid["repositories"][control_plane] = invalid["repositories"][REPOSITORY]
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(invalid))

        case_variant = policy()
        case_variant["repositories"][control_plane.lower()] = case_variant["repositories"][REPOSITORY]
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(json.dumps(case_variant))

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

    def test_runtime_configuration_errors_emit_bounded_reason_codes(self):
        self.assertEqual(
            _safe_runtime_configuration_reason(RuntimeConfigurationError(
                "A multi-repository policy must name execution_targets")),
            "runtime_policy_execution_targets_required",
        )
        self.assertEqual(
            _safe_runtime_configuration_reason(RuntimeConfigurationError(
                "Allowed paths are invalid for owner/repo")),
            "runtime_policy_allowed_paths_invalid",
        )
        self.assertEqual(
            _safe_runtime_configuration_reason(RuntimeConfigurationError(
                "Execution policy is invalid for owner/repo")),
            "runtime_policy_execution_profile_invalid",
        )
        self.assertEqual(
            _safe_runtime_configuration_reason(RuntimeConfigurationError("unexpected detail")),
            "unclassified_runtime_configuration_error",
        )

    def test_production_dispatch_requires_explicit_owner_approval_interlock(self):
        coordinator = Path(".github/workflows/coordinator-cycle.yml").read_text(encoding="utf-8")
        monitor = Path(".github/workflows/agent-health-monitor.yml").read_text(encoding="utf-8")
        self.assertIn("secrets.OPENFOOTY_RUNTIME_POLICY_JSON || vars.OPENFOOTY_RUNTIME_POLICY_JSON", coordinator)
        self.assertIn("vars.OPENFOOTY_PRODUCTION_DISPATCH_ENABLED == 'true'", coordinator)
        self.assertIn("vars.OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED == 'true'", coordinator)
        self.assertIn("vars.OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED != 'true'", monitor)

    def test_review_repair_prefers_canonical_runtime_policy_variable(self):
        workflow = Path(".github/workflows/auditor-repair-execution.yml").read_text(encoding="utf-8")
        self.assertIn("vars.OPENFOOTY_RUNTIME_POLICY_JSON || secrets.OPENFOOTY_RUNTIME_POLICY_JSON", workflow)
        self.assertNotIn("secrets.OPENFOOTY_RUNTIME_POLICY_JSON || vars.OPENFOOTY_RUNTIME_POLICY_JSON", workflow)
        self.assertIn("vars.OPENFOOTY_REVIEW_REPAIR_ENABLED == 'true'", workflow)
        self.assertIn("vars.OPENFOOTY_REVIEW_REPAIR_OWNER_APPROVED == 'true'", workflow)

    def test_review_repair_skips_executor_when_no_repair_task_is_ready(self):
        workflow = Path(".github/workflows/auditor-repair-execution.yml").read_text(encoding="utf-8")
        execute_step = workflow.split("- name: Execute auditor repair tasks only", 1)[1].split("- name:", 1)[0]
        self.assertIn("if: steps.queue.outputs.needs_executor == 'true'", execute_step)
        self.assertIn("idle_no_ready_repair_tasks", workflow)
        self.assertIn("if: steps.queue.outputs.needs_executor != 'true'", workflow)
        self.assertIn("Verify publisher identity and export expected login", workflow)
        self.assertIn("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN=${login}", workflow)
        self.assertNotIn("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN: ${{ vars.OPENFOOTY_TASK_EXECUTOR_LOGIN }}", workflow)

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


    def test_task_outcome_distinguishes_failed_or_blocked_work_from_green_orchestration(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.scheduler import TaskStatus

        def snapshot(status):
            return SimpleNamespace(tasks=(SimpleNamespace(task_id="issue-1", status=status),))

        self.assertEqual(_summarize_task_outcome(snapshot(TaskStatus.FAILED), ["issue-1"]), "failed")
        self.assertEqual(_summarize_task_outcome(snapshot(TaskStatus.BLOCKED), ["issue-1"]), "blocked")
        self.assertEqual(_summarize_task_outcome(snapshot(TaskStatus.QUEUED), ["issue-1"]), "retry_pending")
        self.assertEqual(_summarize_task_outcome(snapshot(TaskStatus.AWAITING_REVIEW), ["issue-1"]), "awaiting_review")
        self.assertEqual(_summarize_task_outcome(snapshot(TaskStatus.COMPLETED), ["issue-1"]), "completed")
        self.assertEqual(_summarize_task_outcome(snapshot(TaskStatus.COMPLETED), []), "idle")
        self.assertEqual(_summarize_task_outcome(snapshot(TaskStatus.COMPLETED), ["missing"]), "unknown")


    def test_bounded_attempt_validator_rejects_exhausted_or_invalid_budgets(self):
        from openfooty_agents.coordinator.scheduler import validate_attempt_budget
        self.assertTrue(validate_attempt_budget(0, 3))
        self.assertTrue(validate_attempt_budget(2, 3))
        self.assertFalse(validate_attempt_budget(3, 3))
        self.assertFalse(validate_attempt_budget(-1, 3))
        self.assertFalse(validate_attempt_budget(0, 0))
        self.assertFalse(validate_attempt_budget(0, 4))
        self.assertFalse(validate_attempt_budget(True, 3))
        self.assertFalse(validate_attempt_budget(0, True))

    def test_controlled_sandbox_preflight_uses_shared_attempt_validator_and_exact_recovery(self):
        workflow = Path(".github/workflows/controlled-sandbox-only-cycle.yml").read_text(encoding="utf-8")
        self.assertIn("validate_attempt_budget", workflow)
        self.assertIn('item.task_id == "issue-184"', workflow)
        self.assertIn("and item.attempts == 0", workflow)
        self.assertIn('item.attempt_history in known_recovery_histories', workflow)
        self.assertIn('item.last_error in known_recovery_errors', workflow)
        self.assertIn('Patch generation rejected a fixed configuration or input contract (category=unapproved_patch_repair_feedback)', workflow)
        self.assertIn('reconnaissance_sha="", reconnaissance_base_sha=""', workflow)
        self.assertIn('or task.attempts != 0', workflow)

    def test_patch_recovery_has_three_bounded_proposals(self):
        from openfooty_agents.coordinator.production_cycle import _MAX_PATCH_PROPOSAL_ATTEMPTS

        # Correctable model diffs get more than one chance, but retries stay bounded.
        self.assertEqual(_MAX_PATCH_PROPOSAL_ATTEMPTS, 3)

    def test_patch_repair_feedback_includes_bounded_trusted_test_failure_output(self):
        from types import SimpleNamespace

        self.assertEqual(
            _patch_repair_feedback(SimpleNamespace(failure="Patch applied no file changes")),
            "The previous diff applied no file changes. Produce a real, non-empty change to the requested file.",
        )
        self.assertEqual(
            _patch_repair_feedback(SimpleNamespace(failure="Patch failed git apply --check")),
            "The previous diff did not apply to the exact base revision. Rebuild it using exact source lines and correct unified-diff hunk line numbers.",
        )
        feedback = _patch_repair_feedback(SimpleNamespace(
            failure="A trusted test command failed",
            checks=(
                SimpleNamespace(returncode=0, output="passing output"),
                SimpleNamespace(returncode=1, output="\x1b[31mAssertionError\x1b[0m: expected 2, got None"),
            ),
        ))
        self.assertIn("trusted test command failed", feedback)
        self.assertIn("AssertionError: expected 2, got None", feedback)
        self.assertNotIn("passing output", feedback)
        self.assertNotIn("\x1b", feedback)
        self.assertLessEqual(len(feedback), 10_000)
        self.assertEqual(
            _patch_repair_feedback(SimpleNamespace(failure="secret raw worker output")),
            "",
        )
        self.assertEqual(
            _patch_repair_feedback(SimpleNamespace(failure="Patch failed semantic validation")),
            "",
        )


    def test_isolated_execution_diagnostic_records_failure_without_test_output(self):
        from types import SimpleNamespace

        execution = SimpleNamespace(
            failure="A trusted test command failed",
            changed_paths=("tests/test_agent_sandbox.py",),
            checks=(SimpleNamespace(returncode=1, output="sensitive test output"),),
        )
        diagnostic = _isolated_execution_diagnostic(execution)
        self.assertEqual(diagnostic["failure"], "A trusted test command failed")
        self.assertEqual(diagnostic["changed_paths"], ["tests/test_agent_sandbox.py"])
        self.assertEqual(diagnostic["check_returncodes"], [1])
        self.assertNotIn("sensitive test output", json.dumps(diagnostic))

    def test_coordinator_outcome_includes_review_only_completion_and_pending(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.scheduler import TaskStatus

        completed_snapshot = SimpleNamespace(tasks=(SimpleNamespace(task_id="task-1", status=TaskStatus.COMPLETED),))
        pending_snapshot = SimpleNamespace(tasks=(SimpleNamespace(task_id="task-2", status=TaskStatus.AWAITING_REVIEW),))
        completed_cycles = [{"review_completed": ["task-1"], "review_pending": []}]
        pending_cycles = [{"review_completed": [], "review_pending": ["task-2"]}]
        self.assertEqual(_summarize_coordinator_outcome(completed_snapshot, completed_cycles, []), "completed")
        self.assertEqual(_summarize_coordinator_outcome(pending_snapshot, pending_cycles, []), "awaiting_review")

    def test_guarded_merge_reconciliation_is_dry_run_until_owner_policy_opts_in(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus

        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=REPOSITORY, pull_request=42, tested_base_sha="a" * 40,
            tested_tree_sha="b" * 40, required_checks=("unit-tests",),
            auditor_logins=("trusted-auditor",),
        ))
        task = SimpleNamespace(task_id="task-1", status=TaskStatus.AWAITING_REVIEW, checkpoint=checkpoint)
        store = SimpleNamespace(load=lambda: SimpleNamespace(snapshot=SimpleNamespace(tasks=(task,))))
        policy = SimpleNamespace(enabled=False, dry_run=True)
        with (
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI"),
            patch("openfooty_agents.coordinator.production_cycle.load_merge_policy", return_value=policy),
            patch("openfooty_agents.coordinator.production_cycle.execute_gate") as gate,
            patch("openfooty_agents.coordinator.production_cycle.audit_and_submit_review") as audit,
            patch("openfooty_agents.coordinator.production_cycle._has_exact_head_auditor_approval", return_value=False),
            patch("openfooty_agents.coordinator.production_cycle._register_external_review_candidates", return_value=[{"repository": REPOSITORY, "pull_request": 42, "status": "already_registered"}]),
        ):
            result = _run_guarded_merge_reconciliation(
                store, ledger_token="central-ledger-token", target_token="target-token",
                auditor_token="independent-auditor-token",
                policy_path=Path("config/merge_policy.json"),
                publisher_api=make_verified_publisher_api(),
            )
        decision = next(item for item in result if item.get("task_id") == "task-1")
        self.assertEqual(decision["status"], "waiting_for_exact_head_auditor_approval")
        self.assertFalse(decision["merged"])
        gate.assert_not_called()
        audit.assert_not_called()

    def test_review_only_mode_submits_auditor_review_without_calling_merge_gate(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus

        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=REPOSITORY, pull_request=48, tested_base_sha="a" * 40,
            tested_tree_sha="b" * 40, required_checks=("unit-tests",),
            auditor_logins=("trusted-auditor",),
        ))
        task = SimpleNamespace(task_id="task-review-only", status=TaskStatus.AWAITING_REVIEW, checkpoint=checkpoint)
        store = SimpleNamespace(load=lambda: SimpleNamespace(snapshot=SimpleNamespace(tasks=(task,))))
        policy = SimpleNamespace(enabled=False, dry_run=True, auditor_logins=("trusted-auditor",))
        review = {"status": "submitted", "decision": "approved", "head_sha": "d" * 40}
        with (
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI"),
            patch("openfooty_agents.coordinator.production_cycle._register_external_review_candidates",
                  return_value=[{"repository": REPOSITORY, "pull_request": 48, "status": "already_registered"}]),
            patch("openfooty_agents.coordinator.production_cycle.load_merge_policy", return_value=policy),
            patch("openfooty_agents.coordinator.production_cycle._has_exact_head_auditor_approval", return_value=False),
            patch("openfooty_agents.coordinator.production_cycle.audit_and_submit_review", return_value=review) as audit,
            patch("openfooty_agents.coordinator.production_cycle.execute_gate") as gate,
        ):
            result = _run_guarded_merge_reconciliation(
                store, ledger_token="central-ledger-token", target_token="publisher-token",
                auditor_token="independent-auditor-token", review_token="publisher-token",
                policy_path=Path("config/merge_policy.json"),
                publisher_api=make_verified_publisher_api(),
                allow_merge=False,
            )
        decision = next(item for item in result if item.get("task_id") == "task-review-only")
        self.assertEqual(decision["status"], "review_submitted")
        self.assertFalse(decision["merged"])
        self.assertFalse(decision["merge_attempted"])
        audit.assert_called_once()
        gate.assert_not_called()

    def test_merge_reconciliation_never_launches_a_new_independent_review(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus

        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=REPOSITORY, pull_request=49, tested_base_sha="a" * 40,
            tested_tree_sha="b" * 40, required_checks=("unit-tests",),
            auditor_logins=("trusted-auditor",),
        ))
        task = SimpleNamespace(task_id="task-merge-only", status=TaskStatus.AWAITING_REVIEW, checkpoint=checkpoint)
        store = SimpleNamespace(load=lambda: SimpleNamespace(snapshot=SimpleNamespace(tasks=(task,))))
        policy = SimpleNamespace(enabled=True, dry_run=False, auditor_logins=("trusted-auditor",))
        with (
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI"),
            patch("openfooty_agents.coordinator.production_cycle._register_external_review_candidates",
                  return_value=[{"repository": REPOSITORY, "pull_request": 49, "status": "already_registered"}]),
            patch("openfooty_agents.coordinator.production_cycle.load_merge_policy", return_value=policy),
            patch("openfooty_agents.coordinator.production_cycle._has_exact_head_auditor_approval", return_value=False),
            patch("openfooty_agents.coordinator.production_cycle.audit_and_submit_review") as audit,
            patch("openfooty_agents.coordinator.production_cycle.execute_gate") as gate,
        ):
            publisher_api = make_verified_publisher_api()
            result = _run_guarded_merge_reconciliation(
                store, ledger_token="central-ledger-token", target_token="target-token",
                auditor_token="independent-auditor-token", review_token="publisher-token",
                policy_path=Path("config/merge_policy.json"), publisher_api=publisher_api,
                allow_merge=True,
            )
        decision = next(item for item in result if item.get("task_id") == "task-merge-only")
        self.assertEqual(decision["status"], "waiting_for_exact_head_auditor_approval")
        self.assertFalse(decision["merged"])
        self.assertFalse(decision["eligible"] if "eligible" in decision else False)
        audit.assert_not_called()
        gate.assert_not_called()

    def test_exact_head_auditor_preflight_requires_latest_independent_allowlisted_review(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.production_cycle import _has_exact_head_auditor_approval

        head = "d" * 40
        class API:
            def __init__(self, reviews):
                self.reviews = reviews
            def get(self, path):
                if path.endswith("/pulls/44"):
                    return {"state": "open", "draft": False, "merged": False,
                            "head": {"sha": head}, "user": {"login": "author"}}
                if path == "/user":
                    return {"login": "merge-actor"}
                raise AssertionError(path)
            def pages(self, path):
                return self.reviews

        policy = SimpleNamespace(auditor_logins=("Trusted-Auditor",))
        approved = {"user": {"login": "trusted-auditor"}, "state": "APPROVED",
                    "commit_id": head, "submitted_at": "2026-12-09T05:00:00Z"}
        self.assertTrue(_has_exact_head_auditor_approval(API([approved]), REPOSITORY, 44, policy))
        later_rejection = dict(approved, state="CHANGES_REQUESTED", submitted_at="2026-12-09T06:00:00Z")
        self.assertFalse(_has_exact_head_auditor_approval(
            API([approved, later_rejection]), REPOSITORY, 44, policy))
        stale = dict(approved, commit_id="e" * 40)
        self.assertFalse(_has_exact_head_auditor_approval(API([stale]), REPOSITORY, 44, policy))
        self.assertFalse(_has_exact_head_auditor_approval(
            API([approved]), REPOSITORY, 44, policy, publisher_logins=("trusted-auditor",)))

    def test_existing_exact_head_approval_skips_model_audit_even_when_auditor_token_exists(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus

        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=REPOSITORY, pull_request=44, tested_base_sha="a" * 40,
            tested_tree_sha="b" * 40, required_checks=("unit-tests",),
            auditor_logins=("stale-checkpoint-auditor",),
        ))
        task = SimpleNamespace(task_id="task-3", status=TaskStatus.AWAITING_REVIEW, checkpoint=checkpoint)
        store = SimpleNamespace(load=lambda: SimpleNamespace(snapshot=SimpleNamespace(tasks=(task,))))
        policy = SimpleNamespace(enabled=True, dry_run=False, auditor_logins=("trusted-auditor",))
        result_payload = {"decision": {"decision": {
            "eligible": True, "audit_id": "audit-3", "reasons": [],
        }}, "merged": True}
        with (
            patch("openfooty_agents.coordinator.production_cycle._register_external_review_candidates", return_value=[{"repository": REPOSITORY, "pull_request": 44, "status": "already_registered"}]),
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api,
            patch("openfooty_agents.coordinator.production_cycle.load_merge_policy", return_value=policy),
            patch("openfooty_agents.coordinator.production_cycle._has_exact_head_auditor_approval", return_value=True),
            patch("openfooty_agents.coordinator.production_cycle.audit_and_submit_review") as audit,
            patch("openfooty_agents.coordinator.production_cycle.execute_gate", return_value=result_payload) as gate,
        ):
            publisher_api = make_verified_publisher_api()
            api.return_value.get.return_value = {"state": "open", "merged": False, "draft": False, "base": {"ref": "main"}}
            api.return_value.get.return_value = {"state": "open", "merged": False, "draft": False, "base": {"ref": "main"}}
            result = _run_guarded_merge_reconciliation(
                store, ledger_token="central-ledger-token", target_token="target-token",
                auditor_token="configured-but-unneeded-token",
                policy_path=Path("config/merge_policy.json"),
                publisher_api=publisher_api,
            )
        decision = next(item for item in result if item.get("task_id") == "task-3")
        self.assertTrue(decision["merged"])
        self.assertEqual(decision["autonomous_review"]["status"], "existing_exact_head_approval_only")
        audit.assert_not_called()
        self.assertTrue(gate.call_args.kwargs["execute"])

    def test_existing_exact_head_approval_can_merge_without_auditor_token(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus

        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=REPOSITORY, pull_request=43, tested_base_sha="a" * 40,
            tested_tree_sha="b" * 40, required_checks=("unit-tests",),
            auditor_logins=("stale-owner-login",),
        ))
        task = SimpleNamespace(task_id="task-2", status=TaskStatus.COMPLETED, checkpoint=checkpoint)
        store = SimpleNamespace(load=lambda: SimpleNamespace(snapshot=SimpleNamespace(tasks=(task,))))
        policy = SimpleNamespace(enabled=True, dry_run=False)
        result_payload = {"decision": {"decision": {
            "eligible": True, "audit_id": "audit-2", "reasons": [],
        }}, "merged": True}
        with (
            patch("openfooty_agents.coordinator.production_cycle._register_external_review_candidates", return_value=[{"repository": REPOSITORY, "pull_request": 43, "status": "already_registered"}]),
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api,
            patch("openfooty_agents.coordinator.production_cycle.load_merge_policy", return_value=policy),
            patch("openfooty_agents.coordinator.production_cycle._has_exact_head_auditor_approval", return_value=True),
            patch("openfooty_agents.coordinator.production_cycle.audit_and_submit_review") as audit,
            patch("openfooty_agents.coordinator.production_cycle.execute_gate", return_value=result_payload) as gate,
        ):
            publisher_api = make_verified_publisher_api()
            result = _run_guarded_merge_reconciliation(
                store, ledger_token="central-ledger-token", target_token="target-token",
                auditor_token="",
                policy_path=Path("config/merge_policy.json"),
                publisher_api=publisher_api,
            )
        decision = next(item for item in result if item.get("task_id") == "task-2")
        self.assertTrue(decision["merged"])
        self.assertEqual(decision["autonomous_review"]["status"], "existing_exact_head_approval_only")
        self.assertTrue(gate.call_args.kwargs["execute"])
        audit.assert_not_called()

    def test_guarded_reconciliation_keeps_merge_token_out_of_auditor_reads(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus

        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=REPOSITORY, pull_request=46, tested_base_sha="a" * 40,
            tested_tree_sha="b" * 40, required_checks=("unit-tests",),
            auditor_logins=("trusted-auditor",),
        ))
        task = SimpleNamespace(task_id="task-credentials", status=TaskStatus.AWAITING_REVIEW, checkpoint=checkpoint)
        store = SimpleNamespace(load=lambda: SimpleNamespace(snapshot=SimpleNamespace(tasks=(task,))))
        policy = SimpleNamespace(enabled=True, dry_run=False, auditor_logins=("trusted-auditor",))
        publisher_api, merge_api, auditor_api = make_verified_publisher_api(), Mock(), Mock()
        api_by_token = {
            "publisher-token": publisher_api,
            "merge-token": merge_api,
            "auditor-token": auditor_api,
        }
        result_payload = {"decision": {"decision": {
            "eligible": False, "audit_id": "audit-credentials", "reasons": ["pending checks"],
        }}, "merged": False}
        with (
            patch("openfooty_agents.coordinator.production_cycle._register_external_review_candidates", return_value=[{"repository": REPOSITORY, "pull_request": 46, "status": "already_registered"}]),
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI",
                  side_effect=lambda token, **kwargs: api_by_token[token]),
            patch("openfooty_agents.coordinator.production_cycle.load_merge_policy", return_value=policy),
            patch("openfooty_agents.coordinator.production_cycle._has_exact_head_auditor_approval",
                  return_value=False) as preflight,
            patch("openfooty_agents.coordinator.production_cycle.audit_and_submit_review",
                  return_value={"status": "submitted"}) as audit,
            patch("openfooty_agents.coordinator.production_cycle.execute_gate",
                  return_value=result_payload) as gate,
        ):
            _run_guarded_merge_reconciliation(
                store, ledger_token="central-ledger-token", target_token="merge-token",
                auditor_token="auditor-token", review_token="publisher-token",
                policy_path=Path("config/merge_policy.json"), publisher_api=publisher_api,
                allow_merge=False,
            )

        self.assertIs(preflight.call_args.args[0], publisher_api)
        self.assertIs(preflight.call_args.kwargs["merge_api"], publisher_api)
        self.assertIs(audit.call_args.args[0], publisher_api)
        self.assertIs(audit.call_args.args[1], auditor_api)
        gate.assert_not_called()

    def test_closed_or_merged_pull_requests_are_skipped_before_review_or_merge(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus

        for state, merged, expected in (
            ("closed", True, "already_merged"),
            ("closed", False, "closed_without_merge"),
        ):
            with self.subTest(state=state, merged=merged):
                checkpoint = encode_review_checkpoint(ReviewCheckpoint(
                    repository=REPOSITORY, pull_request=45, tested_base_sha="a" * 40,
                    tested_tree_sha="b" * 40, required_checks=("unit-tests",),
                    auditor_logins=("trusted-auditor",),
                ))
                task = SimpleNamespace(task_id="task-closed", status=TaskStatus.AWAITING_REVIEW, checkpoint=checkpoint)
                store = SimpleNamespace(load=lambda: SimpleNamespace(snapshot=SimpleNamespace(tasks=(task,))))
                with (
                    patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api,
                    patch("openfooty_agents.coordinator.production_cycle._register_external_review_candidates", return_value=[{"repository": REPOSITORY, "pull_request": 45, "status": "already_registered"}]),
                    patch("openfooty_agents.coordinator.production_cycle.load_merge_policy",
                          return_value=SimpleNamespace(enabled=True, dry_run=False)),
                    patch("openfooty_agents.coordinator.production_cycle.execute_gate") as gate,
                ):
                    publisher_api = make_verified_publisher_api({"state": state, "merged": merged})
                    result = _run_guarded_merge_reconciliation(
                        store, ledger_token="central-ledger-token", target_token="target-token",
                        auditor_token="", policy_path=Path("config/merge_policy.json"),
                        publisher_api=publisher_api,
                    )
                decision = next(item for item in result if item.get("task_id") == "task-closed")
                self.assertEqual(decision["status"], expected)
                self.assertFalse(gate.called)
                self.assertEqual(decision["merged"], merged)

    def test_guarded_reconciliation_skips_draft_and_non_main_prs_before_auditing(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus

        policy = SimpleNamespace(
            enabled=True, dry_run=False, auditor_logins=("trusted-auditor",),
            allowed_base_branches=("main",),
        )
        cases = (
            ({"state": "open", "merged": False, "draft": True,
              "base": {"ref": "main"}}, "draft_not_reviewable"),
            ({"state": "open", "merged": False, "draft": False,
              "base": {"ref": "feat/dependency"}}, "waiting_for_allowed_base_branch"),
        )
        for pr, expected in cases:
            with self.subTest(expected=expected):
                checkpoint = encode_review_checkpoint(ReviewCheckpoint(
                    repository=REPOSITORY, pull_request=47, tested_base_sha="a" * 40,
                    tested_tree_sha="b" * 40, required_checks=("unit-tests",),
                    auditor_logins=("trusted-auditor",),
                ))
                task = SimpleNamespace(
                    task_id="task-ineligible", status=TaskStatus.AWAITING_REVIEW,
                    checkpoint=checkpoint,
                )
                store = SimpleNamespace(
                    load=lambda: SimpleNamespace(snapshot=SimpleNamespace(tasks=(task,))),
                )
                with (
                    patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api,
                    patch("openfooty_agents.coordinator.production_cycle._register_external_review_candidates", return_value=[{"repository": REPOSITORY, "pull_request": 47, "status": "already_registered"}]),
                    patch("openfooty_agents.coordinator.production_cycle.load_merge_policy", return_value=policy),
                    patch("openfooty_agents.coordinator.production_cycle.audit_and_submit_review") as audit,
                    patch("openfooty_agents.coordinator.production_cycle.execute_gate") as gate,
                ):
                    publisher_api = make_verified_publisher_api(pr)
                    result = _run_guarded_merge_reconciliation(
                        store, ledger_token="central-ledger-token", target_token="target-token",
                        auditor_token="auditor-token", policy_path=Path("config/merge_policy.json"),
                        publisher_api=publisher_api,
                    )
                decision = next(item for item in result if item.get("task_id") == "task-ineligible")
                self.assertEqual(decision["status"], expected)
                audit.assert_not_called()
                gate.assert_not_called()

    def test_engineering2_repairs_the_existing_pr_head_instead_of_creating_a_new_pr(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        import hashlib
        from openfooty_agents.coordinator.review import ReviewCheckpoint, decode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import Task, WorkItem, attach_reconnaissance
        from openfooty_agents.execution.sandbox import CheckResult, ExecutionResult

        head = "d" * 40
        base = "b" * 40
        scan_id = "a" * 64
        patch_text = "diff --git a/src/feature.py b/src/feature.py\\n"
        task = Task(
            task_id="repair-task-42",
            repository=REPOSITORY,
            title="Repair reviewed PR",
            priority=1,
            work_items=(WorkItem(
                "finding-1", "Address reviewer finding",
                ("src/feature.py",), ("Handle missing values",),
            ),),
            acceptance_criteria=("Handle missing values",),
            repair_of="original-task",
            role="engineering2",
            repair_pull_request=42,
            repair_branch="agent/feature-branch",
            repair_head_sha=head,
            repair_pr_base_sha=base,
        )
        task = attach_reconnaissance(task, scan_id, head)
        report = {
            "scan_id": scan_id,
            "git": {"head_sha": head},
            "safe_project_context": {},
            "repository": REPOSITORY,
        }
        reports = {task.task_id: report}
        executor = ProductionExecutor(
            read_token="read-token",
            publisher_token="publisher-token",
            runtime_policy=json.dumps(policy()),
            image="openfooty-agent-executor:runtime",
            reconnaissance_reports=reports,
        )
        publisher_instance = SimpleNamespace(
            update_reviewed_pull_request=Mock(
                return_value=SimpleNamespace(pull_request_number=42),
            ),
            publish_pull_request=Mock(),
        )

        def checkout(repository, token, destination, *, ref="main"):
            self.assertEqual(ref, "agent/feature-branch")
            destination.mkdir(parents=True, exist_ok=True)
            source = destination / "src" / "feature.py"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("VALUE = 1\\n", encoding="utf-8")
            return head

        proposal = SimpleNamespace(patch=patch_text, summary="Handle null values")
        def execute_patch(*args, **kwargs):
            checkout_path = kwargs["checkout"]
            changed = checkout_path / "src" / "feature.py"
            changed.write_text("VALUE = 2\\n", encoding="utf-8")
            return ExecutionResult(
                True,
                ("src/feature.py",),
                (CheckResult(("python", "-m", "unittest"), 0, "ok"),),
                "",
                head,
                hashlib.sha256(patch_text.encode("utf-8")).hexdigest(),
                "c" * 40,
            )

        with (
            patch("openfooty_agents.coordinator.executor._git_checkout", side_effect=checkout),
            patch("openfooty_agents.coordinator.executor.generate_code_patch_proposal_for_role", return_value=proposal),
            patch("openfooty_agents.coordinator.executor.run_isolated_patch", side_effect=execute_patch),
            patch("openfooty_agents.coordinator.executor.GitHubPullRequestPublisher", return_value=publisher_instance),
        ):
            outcome = executor(task)

        self.assertTrue(outcome.awaiting_review)
        checkpoint = decode_review_checkpoint(outcome.checkpoint)
        self.assertEqual(checkpoint.pull_request, 42)
        self.assertEqual(checkpoint.tested_base_sha, base)
        self.assertEqual(checkpoint.tested_tree_sha, "c" * 40)
        publisher_instance.update_reviewed_pull_request.assert_called_once()
        call = publisher_instance.update_reviewed_pull_request.call_args.kwargs
        self.assertEqual(call["pull_request"], 42)
        self.assertEqual(call["branch"], "agent/feature-branch")
        self.assertEqual(call["expected_head_sha"], head)
        self.assertEqual(call["tested_base_sha"], base)
        publisher_instance.publish_pull_request.assert_not_called()

        bad_publisher = SimpleNamespace(
            update_reviewed_pull_request=Mock(),
            publish_pull_request=Mock(),
        )
        bad_executor = ProductionExecutor(
            read_token="read-token",
            publisher_token="publisher-token",
            runtime_policy=json.dumps(policy()),
            image="openfooty-agent-executor:runtime",
            reconnaissance_reports=reports,
        )
        def execute_wrong_base(*args, **kwargs):
            result = execute_patch(*args, **kwargs)
            from dataclasses import replace as dataclass_replace
            return dataclass_replace(result, base_sha="e" * 40)

        with (
            patch("openfooty_agents.coordinator.executor._git_checkout", side_effect=checkout),
            patch("openfooty_agents.coordinator.executor.generate_code_patch_proposal_for_role", return_value=proposal),
            patch("openfooty_agents.coordinator.executor.run_isolated_patch", side_effect=execute_wrong_base),
            patch("openfooty_agents.coordinator.executor.GitHubPullRequestPublisher", return_value=bad_publisher),
        ):
            rejected = bad_executor(task)
        self.assertFalse(rejected.success)
        self.assertEqual(rejected.failure_kind, FailureKind.INVALID_OUTPUT)
        self.assertIn("does not match the exact checked-out base", rejected.message)
        bad_publisher.update_reviewed_pull_request.assert_not_called()
        bad_publisher.publish_pull_request.assert_not_called()

        moved_publisher = SimpleNamespace(
            update_reviewed_pull_request=Mock(),
            publish_pull_request=Mock(),
        )
        moved_executor = ProductionExecutor(
            read_token="read-token",
            publisher_token="publisher-token",
            runtime_policy=json.dumps(policy()),
            image="openfooty-agent-executor:runtime",
            reconnaissance_reports=reports,
        )

        def moved_checkout(repository, token, destination, *, ref="main"):
            self.assertEqual(ref, "agent/feature-branch")
            destination.mkdir(parents=True, exist_ok=True)
            source = destination / "src" / "feature.py"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("VALUE = 1\n", encoding="utf-8")
            return "e" * 40

        with (
            patch("openfooty_agents.coordinator.executor._git_checkout", side_effect=moved_checkout),
            patch("openfooty_agents.coordinator.executor.GitHubPullRequestPublisher", return_value=moved_publisher),
        ):
            moved = moved_executor(task)
        self.assertFalse(moved.success)
        self.assertEqual(moved.failure_kind, FailureKind.TRANSIENT)
        self.assertIn("Reviewed PR branch moved", moved.message)
        moved_publisher.update_reviewed_pull_request.assert_not_called()
        moved_publisher.publish_pull_request.assert_not_called()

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


    def test_checked_in_sandbox_policy_does_not_require_manual_owner_signoff(self):
        parsed = load_runtime_policy(Path("config/runtime_policy.json").read_text(encoding="utf-8"))
        sandbox = parsed["repositories"]["OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"]
        self.assertFalse(sandbox["owner_signoff_required"])
        self.assertEqual(sandbox["owner_logins"], [])
        self.assertEqual(parsed["auditor_logins"], ["CyGhJa002"])

    def test_merge_only_cli_runs_without_enabling_task_dispatch(self):
        from unittest.mock import patch
        from io import StringIO
        import contextlib

        output = StringIO()
        with patch.dict("os.environ", {
            "GITHUB_TOKEN": "central-ledger-token",
            "OPENFOOTY_MERGE_TOKEN": "dedicated-merge-token",
            "OPENFOOTY_AUDITOR_TOKEN": "dedicated-auditor-token",
            "TARGET_REPOSITORY_PUBLISHER_TOKEN": "dedicated-publisher-token",
        }, clear=True), \
             patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api, \
             patch("openfooty_agents.coordinator.production_cycle.GitHubContentsLedgerStore") as store, \
             patch("openfooty_agents.coordinator.production_cycle._run_guarded_merge_reconciliation",
                   return_value=[{"merged": False, "eligible": False}]) as reconcile, \
             contextlib.redirect_stdout(output):
            code = main(["--reconcile-merges-only"])
        self.assertEqual(code, 0)
        self.assertIn("merge_reconciliation_only", output.getvalue())
        self.assertIn('"executor_identity_verified": true', output.getvalue())
        api.return_value.get.assert_not_called()
        reconcile.assert_called_once()
        self.assertIsNone(reconcile.call_args.kwargs["publisher_api"])
        self.assertEqual(reconcile.call_args.kwargs["review_token"], "dedicated-publisher-token")
        self.assertEqual(reconcile.call_args.kwargs["ledger_token"], "central-ledger-token")
        self.assertEqual(reconcile.call_args.kwargs["target_token"], "dedicated-merge-token")
        self.assertEqual(reconcile.call_args.kwargs["auditor_token"], "dedicated-auditor-token")


    def test_merge_only_cli_returns_failure_when_reconciliation_is_blocked(self):
        import contextlib
        from io import StringIO
        from unittest.mock import patch
        import os

        output = StringIO()
        with (
            patch.dict(os.environ, {
                "GITHUB_TOKEN": "central-ledger-token",
                "OPENFOOTY_MERGE_TOKEN": "dedicated-merge-token",
                "OPENFOOTY_AUDITOR_TOKEN": "dedicated-auditor-token",
                "TARGET_REPOSITORY_PUBLISHER_TOKEN": "dedicated-publisher-token",
            }, clear=True),
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api,
            patch("openfooty_agents.coordinator.production_cycle.GitHubContentsLedgerStore"),
            patch(
                "openfooty_agents.coordinator.production_cycle._run_guarded_merge_reconciliation",
                return_value=[{
                    "task_id": "external-pr-review-370",
                    "status": "blocked",
                    "reason_code": "github_api_request_budget_reserved_for_other_identities",
                }],
            ),
            contextlib.redirect_stdout(output),
        ):
            api.return_value.get.return_value = {"login": "publisher-login"}
            code = main(["--reconcile-merges-only"])

        self.assertEqual(code, 1)
        result = json.loads(output.getvalue())
        self.assertFalse(result["ok"])
        self.assertEqual(result["merge_decisions"][0]["status"], "blocked")

    def test_review_only_cli_tolerates_pending_repairs(self):
        import contextlib
        from io import StringIO
        from unittest.mock import patch
        import os

        output = StringIO()
        with (
            patch.dict(os.environ, {
                "GITHUB_TOKEN": "central-ledger-token",
                "TARGET_REPOSITORY_PUBLISHER_TOKEN": "dedicated-publisher-token",
            }, clear=True),
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api,
            patch("openfooty_agents.coordinator.production_cycle.GitHubContentsLedgerStore"),
            patch(
                "openfooty_agents.coordinator.production_cycle._run_guarded_merge_reconciliation",
                return_value=[
                    {"task_id": "external-pr-review-209",
                     "status": "changes_requested_waiting_for_repair", "merged": False},
                    {"task_id": "external-pr-review-210", "status": "blocked"},
                ],
            ),
            contextlib.redirect_stdout(output),
        ):
            api.return_value.get.return_value = {"login": "publisher-login"}
            code = main(["--review-open-prs-only"])

        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output.getvalue())["ok"])

    def test_review_only_cli_fails_when_an_approval_states_nothing(self):
        import contextlib
        from io import StringIO
        from unittest.mock import patch
        import os

        output = StringIO()
        with (
            patch.dict(os.environ, {
                "GITHUB_TOKEN": "central-ledger-token",
                "TARGET_REPOSITORY_PUBLISHER_TOKEN": "dedicated-publisher-token",
                "OPENFOOTY_AUDITOR_TOKEN": "independent-auditor-token",
            }, clear=True),
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api,
            patch("openfooty_agents.coordinator.production_cycle.GitHubContentsLedgerStore"),
            patch(
                "openfooty_agents.coordinator.production_cycle._order_open_pull_request_reviews",
                return_value=[{
                    "repository": REPOSITORY, "pull_request": 611,
                    "status": "empty_body_approval", "decision": "approved",
                    "body_bytes": 240,
                }],
            ),
            patch(
                "openfooty_agents.coordinator.production_cycle._run_guarded_merge_reconciliation",
                return_value=[],
            ),
            contextlib.redirect_stdout(output),
        ):
            api.return_value.get.return_value = {"login": "publisher-login"}
            code = main(["--review-open-prs-only"])

        payload = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["review_order_counts"], {"empty_body_approval": 1})
        self.assertEqual(payload["review_order_failures"], ["empty_body_approval"])

    def test_review_only_cli_succeeds_and_counts_ordered_reviews(self):
        import contextlib
        from io import StringIO
        from unittest.mock import patch
        import os

        output = StringIO()
        with (
            patch.dict(os.environ, {
                "GITHUB_TOKEN": "central-ledger-token",
                "TARGET_REPOSITORY_PUBLISHER_TOKEN": "dedicated-publisher-token",
                "OPENFOOTY_AUDITOR_TOKEN": "independent-auditor-token",
            }, clear=True),
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api,
            patch("openfooty_agents.coordinator.production_cycle.GitHubContentsLedgerStore"),
            patch(
                "openfooty_agents.coordinator.production_cycle._order_open_pull_request_reviews",
                return_value=[
                    {"repository": REPOSITORY, "pull_request": 611, "status": "review_ordered"},
                    {"repository": REPOSITORY, "pull_request": 612, "status": "already_reviewed"},
                    {"repository": REPOSITORY, "pull_request": 613, "status": "draft_not_reviewable"},
                ],
            ),
            patch(
                "openfooty_agents.coordinator.production_cycle._run_guarded_merge_reconciliation",
                return_value=[],
            ),
            contextlib.redirect_stdout(output),
        ):
            api.return_value.get.return_value = {"login": "publisher-login"}
            code = main(["--review-open-prs-only"])

        payload = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["review_order_counts"], {
            "review_ordered": 1, "already_reviewed": 1, "draft_not_reviewable": 1,
        })
        self.assertEqual(payload["review_order_failures"], [])

    def test_merge_only_cli_fails_when_changes_requested_need_repair(self):
        import contextlib
        from io import StringIO
        from unittest.mock import patch
        import os

        output = StringIO()
        with (
            patch.dict(os.environ, {
                "GITHUB_TOKEN": "central-ledger-token",
                "OPENFOOTY_MERGE_TOKEN": "dedicated-merge-token",
                "OPENFOOTY_AUDITOR_TOKEN": "dedicated-auditor-token",
                "TARGET_REPOSITORY_PUBLISHER_TOKEN": "dedicated-publisher-token",
            }, clear=True),
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api,
            patch("openfooty_agents.coordinator.production_cycle.GitHubContentsLedgerStore"),
            patch(
                "openfooty_agents.coordinator.production_cycle._run_guarded_merge_reconciliation",
                return_value=[{
                    "task_id": "external-pr-review-209",
                    "status": "changes_requested_waiting_for_repair",
                    "merged": False,
                }],
            ),
            contextlib.redirect_stdout(output),
        ):
            api.return_value.get.return_value = {"login": "publisher-login"}
            code = main(["--reconcile-merges-only"])

        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output.getvalue())["ok"])

    def test_merge_only_cli_fails_when_review_intake_is_blocked(self):
        import contextlib
        from io import StringIO
        from unittest.mock import patch
        import os

        output = StringIO()
        with (
            patch.dict(os.environ, {
                "GITHUB_TOKEN": "central-ledger-token",
                "OPENFOOTY_MERGE_TOKEN": "dedicated-merge-token",
                "OPENFOOTY_AUDITOR_TOKEN": "dedicated-auditor-token",
                "TARGET_REPOSITORY_PUBLISHER_TOKEN": "dedicated-publisher-token",
            }, clear=True),
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api,
            patch("openfooty_agents.coordinator.production_cycle.GitHubContentsLedgerStore"),
            patch(
                "openfooty_agents.coordinator.production_cycle._run_guarded_merge_reconciliation",
                return_value=[{
                    "review_intake": {
                        "pull_request": 370,
                        "status": "registration_blocked",
                        "reason": "github_api_transport_error",
                    },
                }],
            ),
            contextlib.redirect_stdout(output),
        ):
            api.return_value.get.return_value = {"login": "publisher-login"}
            code = main(["--reconcile-merges-only"])

        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output.getvalue())["ok"])

    def test_external_pr_review_intake_registers_only_exact_head_verified_prs(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot
        from openfooty_agents.coordinator.scheduler import TaskStatus
        from openfooty_agents.coordinator.review import decode_review_checkpoint

        repository = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        head, base, tree = "d" * 40, "b" * 40, "c" * 40

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot(())
                self.saves = 0
            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha="ledger-blob")
            def save(self, snapshot, expected_blob_sha):
                self.assert_sha = expected_blob_sha
                self.snapshot = snapshot
                self.saves += 1
                return SimpleNamespace(snapshot=snapshot, blob_sha="new-ledger-blob")

        class API:
            def pages(self, path):
                if path.startswith(
                    "/repos/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/"
                ) and path.endswith("/pulls?state=open&per_page=100"):
                    return [{"number": 155}]
                if path.endswith("/pulls/155/files?per_page=100"):
                    return [{"filename": ".github/workflows/example.yml"}]
                return []
            def get(self, path):
                if path.endswith("/branches/main"):
                    return {"commit": {"sha": base}}
                if path.endswith("/pulls/155"):
                    return {
                        "state": "open", "draft": False, "merged": False, "mergeable": True,
                        "base": {"ref": "main", "sha": base},
                        "head": {"sha": head},
                    }
                if "/actions/runs?" in path:
                    return {"workflow_runs": [{
                        "head_sha": head,
                        "pull_requests": [{"number": 155, "base": {"sha": base}}],
                    }]}
                if path.endswith("/actions/runs/123"):
                    return {"path": ".github/workflows/auditor-review-reconciliation.yml"}
                if path.endswith("/check-runs?per_page=100"):
                    return {"total_count": 3, "check_runs": [
                        {"name": "unit-tests", "head_sha": head, "status": "completed", "conclusion": "success"},
                        {"name": "offline-runtime-acceptance", "head_sha": head, "status": "completed", "conclusion": "success"},
                        {"name": "reconcile", "head_sha": head, "status": "in_progress",
                         "details_url": "https://github.com/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/actions/runs/123/job/456"},
                    ]}
                if path.endswith(f"/commits/{head}"):
                    return {"commit": {"tree": {"sha": tree}}}
                raise AssertionError(f"Unexpected API path: {path}")

        store, api = Store(), API()
        results = _register_external_review_candidates(
            store, api, Path("config/merge_policy.json"),
        )
        self.assertEqual(results[0]["status"], "registered_for_independent_review")
        self.assertEqual(store.saves, 1)
        self.assertEqual(len(store.snapshot.tasks), 1)
        task = store.snapshot.tasks[0]
        self.assertEqual(task.status, TaskStatus.AWAITING_REVIEW)
        self.assertEqual(task.role, "evidence_review")
        checkpoint = decode_review_checkpoint(task.checkpoint)
        self.assertEqual(checkpoint.repository, repository)
        self.assertEqual(checkpoint.pull_request, 155)
        self.assertEqual(checkpoint.tested_base_sha, base)
        self.assertEqual(checkpoint.tested_tree_sha, tree)

        repeated = _register_external_review_candidates(
            store, api, Path("config/merge_policy.json"),
        )
        self.assertEqual(repeated[0]["status"], "already_registered")
        self.assertEqual(store.saves, 1)

    def test_sandbox_pull_requests_are_registered_for_independent_review(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot
        from openfooty_agents.coordinator.scheduler import TaskStatus
        from openfooty_agents.coordinator.review import decode_review_checkpoint

        sandbox = "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"
        actions = "OpenFooty-Data-Engine/OpenFooty-Agent-Actions"
        head, base, tree = "a" * 40, "b" * 40, "c" * 40
        config = json.loads(Path("config/merge_policy.json").read_text(encoding="utf-8"))
        self.assertIn(sandbox, config["review_intake_repositories"])
        self.assertIn(actions, config["allowed_repositories"])
        self.assertEqual(config["required_checks_by_repository"][actions], ["test"])

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot(())
                self.saves = 0

            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha="ledger-blob")

            def save(self, snapshot, expected_blob_sha):
                self.snapshot = snapshot
                self.saves += 1
                return SimpleNamespace(snapshot=snapshot, blob_sha="new-ledger-blob")

        class API:
            def pages(self, path):
                if path == f"/repos/{sandbox}/pulls?state=open&per_page=100":
                    return [{"number": 5}]
                if path == f"/repos/{sandbox}/pulls/5/files?per_page=100":
                    return [{"filename": "tests/test_agent_sandbox.py"}]
                return []

            def get(self, path):
                if path == f"/repos/{sandbox}/branches/main":
                    return {"commit": {"sha": base}}
                if path == f"/repos/{sandbox}/pulls/5":
                    return {
                        "state": "open", "draft": False, "merged": False, "mergeable": True,
                        "base": {"ref": "main", "sha": base},
                        "head": {"sha": head, "repo": {"full_name": sandbox}},
                    }
                if path == f"/repos/{sandbox}/commits/{head}":
                    return {"commit": {"tree": {"sha": tree}}}
                raise AssertionError(f"Unexpected API path: {path}")

        store, api = Store(), API()
        results = _register_external_review_candidates(
            store, api, Path("config/merge_policy.json"),
        )
        sandbox_results = [item for item in results if item.get("repository") == sandbox]
        self.assertEqual(len(sandbox_results), 1)
        self.assertEqual(sandbox_results[0]["status"], "registered_for_independent_review")
        self.assertEqual(
            sandbox_results[0]["task_id"],
            "external-pr-review-openfooty-agent-sandbox-5",
        )
        task = store.snapshot.tasks[0]
        self.assertEqual(task.repository, sandbox)
        self.assertEqual(task.status, TaskStatus.AWAITING_REVIEW)
        self.assertEqual(task.role, "evidence_review")
        checkpoint = decode_review_checkpoint(task.checkpoint)
        self.assertEqual(checkpoint.repository, sandbox)
        self.assertEqual(checkpoint.pull_request, 5)
        self.assertEqual(checkpoint.tested_base_sha, base)
        self.assertEqual(checkpoint.tested_tree_sha, tree)
        self.assertEqual(checkpoint.required_checks, ("sandbox-tests",))
        self.assertEqual(
            task.work_items[0].paths,
            ("tests/test_agent_sandbox.py",),
        )

    def test_review_registration_leaves_the_published_engineering_task_intact(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem

        sandbox = "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"
        head, base, tree = "a" * 40, "b" * 40, "c" * 40
        engineering = Task(
            task_id="sandbox-json-sorted-stability",
            repository=sandbox,
            title="Add a deterministic JSON encoding test",
            priority=2,
            work_items=(WorkItem(
                item_id="sandbox-json-sorted-stability",
                title="Add a sorted-JSON equality test",
                paths=("tests/test_agent_sandbox.py",),
                acceptance_criteria=("Only tests/test_agent_sandbox.py is modified",),
            ),),
            acceptance_criteria=("The sandbox-tests check passes",),
            status=TaskStatus.AWAITING_REVIEW,
            checkpoint=encode_review_checkpoint(ReviewCheckpoint(
                repository=sandbox, pull_request=5,
                tested_base_sha="1" * 40, tested_tree_sha="2" * 40,
                required_checks=("sandbox-tests",), auditor_logins=("CyGhJa002",),
            )),
            role="engineering",
        )

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot((engineering,))
                self.saves = 0

            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha="ledger-blob")

            def save(self, snapshot, expected_blob_sha):
                self.snapshot = snapshot
                self.saves += 1
                return SimpleNamespace(snapshot=snapshot, blob_sha="new-ledger-blob")

        class API:
            def pages(self, path):
                if path == f"/repos/{sandbox}/pulls?state=open&per_page=100":
                    return [{"number": 5}]
                if path == f"/repos/{sandbox}/pulls/5/files?per_page=100":
                    return [{"filename": "tests/test_agent_sandbox.py"}]
                return []

            def get(self, path):
                if path == f"/repos/{sandbox}/branches/main":
                    return {"commit": {"sha": base}}
                if path == f"/repos/{sandbox}/pulls/5":
                    return {
                        "state": "open", "draft": False, "merged": False, "mergeable": True,
                        "base": {"ref": "main", "sha": base},
                        "head": {"sha": head, "repo": {"full_name": sandbox}},
                    }
                if path == f"/repos/{sandbox}/commits/{head}":
                    return {"commit": {"tree": {"sha": tree}}}
                raise AssertionError(f"Unexpected API path: {path}")

        store = Store()
        results = _register_external_review_candidates(
            store, API(), Path("config/merge_policy.json"),
        )
        sandbox_results = [item for item in results if item.get("repository") == sandbox]
        self.assertEqual(sandbox_results[0]["status"], "registered_for_independent_review")
        by_id = {task.task_id: task for task in store.snapshot.tasks}
        self.assertEqual(len(by_id), 2)
        self.assertEqual(by_id["sandbox-json-sorted-stability"], engineering)
        review = by_id["external-pr-review-openfooty-agent-sandbox-5"]
        self.assertEqual(review.role, "evidence_review")
        self.assertEqual(review.status, TaskStatus.AWAITING_REVIEW)

        repeated = _register_external_review_candidates(
            store, API(), Path("config/merge_policy.json"),
        )
        repeated_sandbox = [item for item in repeated if item.get("repository") == sandbox]
        self.assertEqual(repeated_sandbox[0]["status"], "already_registered")
        self.assertEqual(len(store.snapshot.tasks), 2)


    def test_external_pr_intake_identifies_forbidden_base_branch_update(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from openfooty_agents.coordinator.ledger import LedgerSnapshot

        repository = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        head, old_base, live_main = "d" * 40, "b" * 40, "c" * 40

        class Store:
            def load(self):
                return SimpleNamespace(snapshot=LedgerSnapshot(()), blob_sha="ledger-blob")

        class API:
            def pages(self, path):
                if path.startswith(
                    "/repos/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/"
                ) and path.endswith("/pulls?state=open&per_page=100"):
                    return [{"number": 155}]
                return []

            def get(self, path):
                if path.endswith("/pulls/155"):
                    return {
                        "state": "open", "draft": False, "merged": False,
                        "mergeable": True,
                        "base": {"ref": "main", "sha": old_base},
                        "head": {"sha": head, "repo": {"full_name": repository}},
                    }
                if path.endswith("/branches/main"):
                    return {"commit": {"sha": live_main}}
                raise AssertionError(path)

            def request(self, method, path, body=None):
                raise RuntimeError("github_api_http_403_forbidden")

        with patch(
            "openfooty_agents.coordinator.production_cycle._close_pr_when_changes_are_already_on_main",
            return_value=None,
        ):
            results = _register_external_review_candidates(
                Store(), API(), Path("config/merge_policy.json"),
            )

        self.assertEqual(results[0]["status"], "registration_blocked")
        self.assertEqual(results[0]["stage"], "branch_update")
        self.assertEqual(results[0]["reason"], "github_api_http_403_forbidden")

    def test_external_pr_intake_reports_safe_failure_stage(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot

        repository = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"

        class Store:
            def load(self):
                return SimpleNamespace(snapshot=LedgerSnapshot(()), blob_sha="ledger-blob")

        class API:
            def pages(self, path):
                if path.startswith(
                    "/repos/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/"
                ) and path.endswith("/pulls?state=open&per_page=100"):
                    return [{"number": 155}]
                return []

            def get(self, path):
                if path.endswith("/pulls/155"):
                    raise RuntimeError("github_api_http_403_forbidden")
                raise AssertionError(path)

        results = _register_external_review_candidates(
            Store(), API(), Path("config/merge_policy.json"),
        )
        self.assertEqual(results[0]["status"], "registration_blocked")
        self.assertEqual(results[0]["stage"], "pull_request_snapshot")
        self.assertEqual(results[0]["reason"], "github_api_http_403_forbidden")

    def test_external_pr_intake_reports_drafts_and_non_main_dependencies(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot

        repository = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"

        class Store:
            def load(self):
                return SimpleNamespace(snapshot=LedgerSnapshot(()), blob_sha="ledger-blob")

        class API:
            def pages(self, path):
                if path.startswith(
                    "/repos/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/"
                ) and path.endswith("/pulls?state=open&per_page=100"):
                    return [{"number": 338}, {"number": 371}]
                return []

            def get(self, path):
                if path.endswith("/pulls/338"):
                    return {
                        "state": "open", "draft": True, "merged": False,
                        "base": {"ref": "main", "sha": "a" * 40},
                        "head": {"sha": "b" * 40},
                    }
                if path.endswith("/pulls/371"):
                    return {
                        "state": "open", "draft": False, "merged": False,
                        "base": {"ref": "feat/dependency", "sha": "a" * 40},
                        "head": {"sha": "c" * 40},
                    }
                raise AssertionError(path)

        results = _register_external_review_candidates(
            Store(), API(), Path("config/merge_policy.json"),
        )
        self.assertEqual(
            [(item["pull_request"], item["status"]) for item in results],
            [
                (338, "draft_not_reviewable"),
                (371, "waiting_for_allowed_base_branch"),
            ],
        )
        self.assertEqual(results[1]["base_branch"], "feat/dependency")

    def test_external_pr_intake_closes_pr_only_when_all_changed_blobs_match_current_main(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot

        repository = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        head, base, live_main = "d" * 40, "b" * 40, "c" * 40
        head_tree, main_tree = "e" * 40, "f" * 40
        blob = "a" * 40

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot(())
            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha="ledger-blob")

        class API:
            def __init__(self):
                self.requests = []
            def pages(self, path):
                if path.startswith(
                    "/repos/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/"
                ) and path.endswith("/pulls?state=open&per_page=100"):
                    return [{"number": 155}]
                if path.endswith("/pulls/155/files?per_page=100"):
                    return [{"filename": "src/fix.py", "status": "modified"}]
                return []
            def get(self, path):
                if path.endswith("/pulls/155"):
                    return {"state": "open", "draft": False, "merged": False,
                            "mergeable": False, "base": {"ref": "main", "sha": base},
                            "head": {"sha": head}}
                if path.endswith("/branches/main"):
                    return {"commit": {"sha": live_main}}
                if path.endswith(f"/compare/{base}...{live_main}"):
                    return {"status": "ahead", "merge_base_commit": {"sha": base}}
                if path.endswith(f"/commits/{head}"):
                    return {"commit": {"tree": {"sha": head_tree}}}
                if path.endswith(f"/commits/{live_main}"):
                    return {"commit": {"tree": {"sha": main_tree}}}
                if path.endswith(f"/git/trees/{head_tree}?recursive=1"):
                    return {"truncated": False, "tree": [{"path": "src/fix.py", "type": "blob", "sha": blob}]}
                if path.endswith(f"/git/trees/{main_tree}?recursive=1"):
                    return {"truncated": False, "tree": [{"path": "src/fix.py", "type": "blob", "sha": blob}]}
                raise AssertionError(f"Unexpected API path: {path}")
            def request(self, method, url, payload):
                self.requests.append((method, url, payload))
                if method == "PATCH":
                    return ({"state": "closed"}, {})
                return ({}, {})

        api, store = API(), Store()
        result = _register_external_review_candidates(store, api, Path("config/merge_policy.json"))
        self.assertEqual(result[0]["status"], "closed_as_already_present_on_main")
        self.assertEqual(result[0]["main_sha"], live_main)
        self.assertEqual(store.snapshot.tasks, ())
        self.assertEqual([item[0] for item in api.requests], ["PATCH", "POST"])
        self.assertTrue(api.requests[0][1].endswith("/pulls/155"))

    def test_external_pr_intake_keeps_pr_open_when_any_changed_blob_differs_from_main(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot

        head, base, live_main = "d" * 40, "b" * 40, "c" * 40
        head_tree, main_tree = "e" * 40, "f" * 40

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot(())
            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha="ledger-blob")

        class API:
            def __init__(self):
                self.requests = []
            def pages(self, path):
                if path.startswith(
                    "/repos/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/"
                ) and path.endswith("/pulls?state=open&per_page=100"):
                    return [{"number": 155}]
                if path.endswith("/pulls/155/files?per_page=100"):
                    return [{"filename": "src/fix.py", "status": "modified"}]
                return []
            def get(self, path):
                if path.endswith("/pulls/155"):
                    return {"state": "open", "draft": False, "merged": False,
                            "mergeable": True, "base": {"ref": "main", "sha": base},
                            "head": {"sha": head, "repo": {"full_name": "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"}}}
                if path.endswith("/branches/main"):
                    return {"commit": {"sha": live_main}}
                if path.endswith(f"/compare/{base}...{live_main}"):
                    return {"status": "ahead", "merge_base_commit": {"sha": base}}
                if path.endswith(f"/commits/{head}"):
                    return {"commit": {"tree": {"sha": head_tree}}}
                if path.endswith(f"/commits/{live_main}"):
                    return {"commit": {"tree": {"sha": main_tree}}}
                if path.endswith(f"/git/trees/{head_tree}?recursive=1"):
                    return {"truncated": False, "tree": [{"path": "src/fix.py", "type": "blob", "sha": "a" * 40}]}
                if path.endswith(f"/git/trees/{main_tree}?recursive=1"):
                    return {"truncated": False, "tree": [{"path": "src/fix.py", "type": "blob", "sha": "9" * 40}]}
                raise AssertionError(f"Unexpected API path: {path}")
            def request(self, method, url, payload):
                self.requests.append((method, url, payload))
                return ({}, {})

        api = API()
        result = _register_external_review_candidates(Store(), api, Path("config/merge_policy.json"))
        self.assertNotEqual(result[0]["status"], "closed_as_already_present_on_main")
        self.assertFalse(any(method == "PATCH" for method, _, _ in api.requests))
        self.assertTrue(any(method == "PUT" for method, _, _ in api.requests))


    def test_review_only_intake_registers_merged_pr_from_immutable_head_parent(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot
        from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem
        from openfooty_agents.coordinator.review import (
            ReviewCheckpoint, decode_review_checkpoint, encode_review_checkpoint,
        )

        repository = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        head, tested_base, live_base, tree = "d" * 40, "b" * 40, "e" * 40, "c" * 40

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot(())
                self.saves = 0
            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha="ledger-blob")
            def save(self, snapshot, expected_blob_sha):
                self.snapshot = snapshot
                self.saves += 1
                return SimpleNamespace(snapshot=snapshot, blob_sha="new-ledger-blob")

        class API:
            def pages(self, path):
                if path.startswith(
                    "/repos/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/"
                ) and path.endswith("/pulls?state=all&per_page=100"):
                    return [{"number": 226}]
                if path.endswith("/pulls/226/commits?per_page=100"):
                    return [
                        {"sha": "a" * 40, "parents": [{"sha": tested_base}]},
                        {"sha": head, "parents": [{"sha": "a" * 40}]},
                    ]
                if path.endswith("/pulls/226/files?per_page=100"):
                    return [{"filename": ".github/workflows/example.yml"}]
                return []
            def get(self, path):
                if path.endswith("/pulls/226"):
                    return {
                        "state": "closed", "draft": False, "merged": True, "mergeable": None,
                        "base": {"ref": "main", "sha": live_base},
                        "head": {"sha": head, "repo": {"full_name": repository}},
                    }
                if path.endswith(f"/commits/{head}"):
                    return {"commit": {"tree": {"sha": tree}}}
                if "/actions/runs?" in path:
                    return {"workflow_runs": [{
                        "head_sha": head, "event": "pull_request",
                        # GitHub omits pull_requests metadata for this already-merged PR.
                        "pull_requests": [],
                    }]}
                if path.endswith("/check-runs?per_page=100"):
                    return {"total_count": 2, "check_runs": [
                        {"name": "unit-tests", "head_sha": head,
                         "status": "completed", "conclusion": "success"},
                        {"name": "offline-runtime-acceptance", "head_sha": head,
                         "status": "completed", "conclusion": "success"},
                    ]}
                raise AssertionError(f"Unexpected API path: {path}")
            def request(self, *args, **kwargs):
                raise AssertionError("Review-only intake must never update a PR branch")

        old_checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=repository, pull_request=226,
            tested_base_sha=tested_base, tested_tree_sha=tree,
            required_checks=("unit-tests", "offline-runtime-acceptance"),
            auditor_logins=("CyGhJa002",),
        ))
        blocked = Task(
            task_id="external-pr-review-openfooty-autonomous-agents-226",
            repository=repository, title="Historical review record for PR #226",
            priority=1,
            work_items=(WorkItem(
                item_id="review-pr-226", title="Review PR #226",
                paths=(".github/workflows/example.yml",),
                acceptance_criteria=("Review exact evidence",),
            ),),
            acceptance_criteria=("Review-only ledger record",),
            status=TaskStatus.BLOCKED, checkpoint=old_checkpoint,
            role="evidence_review", max_attempts=1,
        )
        store = Store()
        store.snapshot = LedgerSnapshot((blocked,))
        results = _register_external_review_candidates(
            store, API(), Path("config/merge_policy.json"),
            include_merged=True, allow_branch_update=False,
        )
        self.assertEqual(results[0]["status"], "registered_for_independent_review")
        self.assertEqual(store.saves, 1)
        self.assertEqual(len(store.snapshot.tasks), 2)
        self.assertEqual(store.snapshot.tasks[0], blocked)
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.BLOCKED)
        task = store.snapshot.tasks[1]
        self.assertEqual(task.status, TaskStatus.AWAITING_REVIEW)
        self.assertNotEqual(task.task_id, blocked.task_id)
        checkpoint = decode_review_checkpoint(task.checkpoint)
        self.assertEqual(checkpoint.pull_request, 226)
        self.assertEqual(checkpoint.tested_base_sha, tested_base)
        self.assertNotEqual(checkpoint.tested_base_sha, live_base)
        self.assertEqual(checkpoint.tested_tree_sha, tree)

    def test_a_non_budget_failure_is_not_treated_as_deferral(self):
        from unittest.mock import patch
        from openfooty_agents.coordinator.production_cycle import (
            _review_reconciliation_pass,
        )

        with patch(
            "openfooty_agents.coordinator.production_cycle._register_external_review_candidates",
            return_value=[],
        ), patch(
            "openfooty_agents.coordinator.production_cycle.reconcile_review_once",
            side_effect=RuntimeError("ledger_write_failed"),
        ):
            with self.assertRaises(RuntimeError):
                _review_reconciliation_pass(
                    object(), object(), object(), Path("config/merge_policy.json"), (),
                )

    def test_review_only_intake_defers_blocked_history_beyond_one_pass(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot
        from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem
        from openfooty_agents.coordinator.review import (
            ReviewCheckpoint, decode_review_checkpoint, encode_review_checkpoint,
        )
        from openfooty_agents.coordinator.production_cycle import (
            MAX_MERGED_INTAKE_PULL_REQUESTS,
        )

        repository = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        owner, name = repository.split("/", 1)
        tested_base, live_base, tree = "b" * 40, "e" * 40, "c" * 40
        numbers = list(range(300, 300 + MAX_MERGED_INTAKE_PULL_REQUESTS + 2))
        heads = {number: f"{number % 10}" * 40 for number in numbers}

        class Store:
            def __init__(self, snapshot):
                self.snapshot = snapshot
                self.saves = 0

            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha="ledger-blob")

            def save(self, snapshot, expected_blob_sha):
                self.snapshot = snapshot
                self.saves += 1
                return SimpleNamespace(snapshot=snapshot, blob_sha="new-ledger-blob")

        class API:
            def __init__(self):
                self.pull_reads = []

            def pages(self, path):
                if path.endswith("/pulls?state=all&per_page=100"):
                    return [{"number": number} for number in numbers]
                for number in numbers:
                    if path.endswith(f"/pulls/{number}/commits?per_page=100"):
                        return [
                            {"sha": "a" * 40, "parents": [{"sha": tested_base}]},
                            {"sha": heads[number], "parents": [{"sha": "a" * 40}]},
                        ]
                    if path.endswith(f"/pulls/{number}/files?per_page=100"):
                        return [{"filename": ".github/workflows/example.yml"}]
                return []

            def get(self, path):
                for number in numbers:
                    if path.endswith(f"/pulls/{number}"):
                        self.pull_reads.append(number)
                        return {
                            "state": "closed", "draft": False, "merged": True,
                            "mergeable": None,
                            "base": {"ref": "main", "sha": live_base},
                            "head": {"sha": heads[number], "repo": {"full_name": repository}},
                        }
                for head in heads.values():
                    if path.endswith(f"/commits/{head}"):
                        return {"commit": {"tree": {"sha": tree}}}
                if "/actions/runs?" in path:
                    return {"workflow_runs": [{
                        "head_sha": path.split("head_sha=")[1].split("&")[0],
                        "event": "pull_request", "pull_requests": [],
                    }]}
                if path.endswith("/check-runs?per_page=100"):
                    head = path.split("/commits/")[1].split("/")[0]
                    return {"total_count": 1, "check_runs": [{
                        "name": "unit-tests", "head_sha": head,
                        "status": "completed", "conclusion": "success",
                    }]}
                raise AssertionError(f"Unexpected API path: {path}")

            def request(self, *args, **kwargs):
                raise AssertionError("Review-only intake must never write")

        def blocked(number):
            return Task(
                task_id=f"external-pr-review-control-plane-{number}",
                repository=repository, title=f"Blocked review record for PR #{number}",
                priority=1,
                work_items=(WorkItem(
                    item_id=f"review-pr-{number}", title=f"Review PR #{number}",
                    paths=(".github/workflows/example.yml",),
                    acceptance_criteria=("Review exact evidence",),
                ),),
                acceptance_criteria=("Review-only ledger record",),
                status=TaskStatus.BLOCKED, role="evidence_review", max_attempts=1,
                last_error="Review-only repositories cannot enter repair dispatch",
                checkpoint=encode_review_checkpoint(ReviewCheckpoint(
                    repository=repository, pull_request=number,
                    tested_base_sha=tested_base, tested_tree_sha=tree,
                    required_checks=("unit-tests",), auditor_logins=("CyGhJa002",),
                )),
            )

        store = Store(LedgerSnapshot(tuple(blocked(number) for number in numbers)))
        api = API()

        first = _register_external_review_candidates(
            store, api, Path("config/merge_policy.json"),
            include_merged=True, allow_branch_update=False,
        )
        self.assertEqual(
            api.pull_reads, numbers[:MAX_MERGED_INTAKE_PULL_REQUESTS],
            "one pass must read a bounded slice of the blocked history",
        )
        self.assertEqual(
            [item["status"] for item in first].count("registered_for_independent_review"),
            MAX_MERGED_INTAKE_PULL_REQUESTS,
        )
        deferred = [item for item in first if item["status"] == "intake_budget_deferred"]
        self.assertEqual(deferred[0]["remaining_pull_requests"], 2)
        awaiting = {
            decode_review_checkpoint(item.checkpoint).pull_request
            for item in store.snapshot.tasks
            if item.status is TaskStatus.AWAITING_REVIEW
        }
        self.assertEqual(awaiting, set(numbers[:MAX_MERGED_INTAKE_PULL_REQUESTS]))

        _register_external_review_candidates(
            store, api, Path("config/merge_policy.json"),
            include_merged=True, allow_branch_update=False,
        )
        self.assertEqual(
            api.pull_reads, numbers,
            "the next pass must continue with the records the first pass deferred",
        )

    def test_review_only_intake_skips_merged_prs_without_blocked_history(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot
        from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem
        from openfooty_agents.coordinator.review import (
            ReviewCheckpoint, encode_review_checkpoint,
        )

        repository = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        head, tested_base, live_base, tree = "d" * 40, "b" * 40, "e" * 40, "c" * 40

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot(())
                self.saves = 0
            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha="ledger-blob")
            def save(self, snapshot, expected_blob_sha):
                self.snapshot = snapshot
                self.saves += 1
                return SimpleNamespace(snapshot=snapshot, blob_sha="new-ledger-blob")

        class API:
            def __init__(self):
                self.gets = []
            def pages(self, path):
                if path.startswith(
                    "/repos/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/"
                ) and path.endswith("/pulls?state=all&per_page=100"):
                    return [
                        {"number": 226, "state": "closed", "merged_at": "2026-01-01T00:00:00Z"},
                        {"number": 227, "state": "closed", "merged_at": "2026-01-01T00:00:00Z"},
                    ]
                if path.endswith("/pulls/226/commits?per_page=100"):
                    return [
                        {"sha": "a" * 40, "parents": [{"sha": tested_base}]},
                        {"sha": head, "parents": [{"sha": "a" * 40}]},
                    ]
                if path.endswith("/pulls/226/files?per_page=100"):
                    return [{"filename": ".github/workflows/example.yml"}]
                return []
            def get(self, path):
                self.gets.append(path)
                if path.endswith("/pulls/226"):
                    return {
                        "state": "closed", "draft": False, "merged": True, "mergeable": None,
                        "base": {"ref": "main", "sha": live_base},
                        "head": {"sha": head, "repo": {"full_name": repository}},
                    }
                if path.endswith(f"/commits/{head}"):
                    return {"commit": {"tree": {"sha": tree}}}
                if "/actions/runs?" in path:
                    return {"workflow_runs": [{
                        "head_sha": head, "event": "pull_request", "pull_requests": [],
                    }]}
                if path.endswith("/check-runs?per_page=100"):
                    return {"total_count": 2, "check_runs": [
                        {"name": "unit-tests", "head_sha": head,
                         "status": "completed", "conclusion": "success"},
                        {"name": "offline-runtime-acceptance", "head_sha": head,
                         "status": "completed", "conclusion": "success"},
                    ]}
                raise AssertionError(f"Unexpected API path: {path}")
            def request(self, *args, **kwargs):
                raise AssertionError("Review-only intake must never update a PR branch")

        old_checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=repository, pull_request=226,
            tested_base_sha=tested_base, tested_tree_sha=tree,
            required_checks=("unit-tests", "offline-runtime-acceptance"),
            auditor_logins=("CyGhJa002",),
        ))
        blocked = Task(
            task_id="external-pr-review-openfooty-autonomous-agents-226",
            repository=repository, title="Historical review record for PR #226",
            priority=1,
            work_items=(WorkItem(
                item_id="review-pr-226", title="Review PR #226",
                paths=(".github/workflows/example.yml",),
                acceptance_criteria=("Review exact evidence",),
            ),),
            acceptance_criteria=("Review-only ledger record",),
            status=TaskStatus.BLOCKED, checkpoint=old_checkpoint,
            role="evidence_review", max_attempts=1,
        )
        store = Store()
        store.snapshot = LedgerSnapshot((blocked,))
        api = API()
        results = _register_external_review_candidates(
            store, api, Path("config/merge_policy.json"),
            include_merged=True, allow_branch_update=False,
        )
        by_pr = {item["pull_request"]: item for item in results}
        self.assertEqual(by_pr[226]["status"], "registered_for_independent_review")
        self.assertEqual(by_pr[227]["status"], "no_blocked_history_to_reconcile")
        self.assertFalse(any(path.endswith("/pulls/227") for path in api.gets))

    def test_external_pr_review_intake_keeps_untrusted_reconcile_checks_blocking(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot

        repository = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        head, base = "d" * 40, "b" * 40

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot(())
                self.saves = 0
            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha="ledger-blob")
            def save(self, snapshot, expected_blob_sha):
                self.snapshot = snapshot
                self.saves += 1
                return SimpleNamespace(snapshot=snapshot, blob_sha="new-ledger-blob")

        class API:
            def pages(self, path):
                if path.startswith(
                    "/repos/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/"
                ) and path.endswith("/pulls?state=open&per_page=100"):
                    return [{"number": 155}]
                if path.endswith("/pulls/155/files?per_page=100"):
                    return [{"filename": ".github/workflows/example.yml"}]
                return []
            def get(self, path):
                if path.endswith("/branches/main"):
                    return {"commit": {"sha": base}}
                if path.endswith("/pulls/155"):
                    return {
                        "state": "open", "draft": False, "merged": False, "mergeable": True,
                        "base": {"ref": "main", "sha": base},
                        "head": {"sha": head},
                    }
                if "/actions/runs?" in path:
                    return {"workflow_runs": [{
                        "head_sha": head,
                        "pull_requests": [{"number": 155, "base": {"sha": base}}],
                    }]}
                if path.endswith("/actions/runs/123"):
                    return {"path": ".github/workflows/untrusted-reconcile.yml"}
                if path.endswith("/check-runs?per_page=100"):
                    return {"total_count": 3, "check_runs": [
                        {"name": "unit-tests", "head_sha": head, "status": "completed", "conclusion": "success"},
                        {"name": "offline-runtime-acceptance", "head_sha": head, "status": "completed", "conclusion": "success"},
                        {"name": "reconcile", "head_sha": head, "status": "in_progress",
                         "details_url": "https://github.com/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/actions/runs/123/job/456"},
                    ]}
                if path.endswith(f"/commits/{head}"):
                    return {"commit": {"tree": {"sha": "c" * 40}}}
                raise AssertionError(f"Unexpected API path: {path}")

        store = Store()
        result = _register_external_review_candidates(
            store, API(), Path("config/merge_policy.json"),
        )
        self.assertEqual(result[0]["status"], "registered_for_independent_review")
        self.assertEqual(store.saves, 1)
        self.assertEqual(len(store.snapshot.tasks), 1)


    def test_external_pr_review_intake_does_not_register_failed_or_stale_checks(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot

        head, base = "d" * 40, "b" * 40

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot(())
                self.saves = 0
            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha="ledger-blob")
            def save(self, snapshot, expected_blob_sha):
                self.snapshot = snapshot
                self.saves += 1
                return SimpleNamespace(snapshot=snapshot, blob_sha="new-ledger-blob")

        class API:
            def pages(self, path):
                if path.startswith(
                    "/repos/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/"
                ) and path.endswith("/pulls?state=open&per_page=100"):
                    return [{"number": 155}]
                return [{"filename": "src/example.py"}] if "/files?" in path else []
            def get(self, path):
                if path.endswith("/branches/main"):
                    return {"commit": {"sha": base}}
                if path.endswith("/pulls/155"):
                    return {"state": "open", "draft": False, "merged": False,
                            "base": {"ref": "main", "sha": base},
                            "head": {"sha": head}}
                if "/actions/runs?" in path:
                    return {"workflow_runs": [{"head_sha": head,
                        "pull_requests": [{"number": 155, "base": {"sha": base}}]}]}
                if path.endswith(f"/commits/{head}"):
                    return {"commit": {"tree": {"sha": "c" * 40}}}
                raise AssertionError(f"Unexpected API path: {path}")

        store = Store()
        result = _register_external_review_candidates(
            store, API(), Path("config/merge_policy.json"),
        )
        self.assertEqual(result[0]["status"], "registered_for_independent_review")
        self.assertEqual(store.saves, 1)
        self.assertEqual(len(store.snapshot.tasks), 1)



    def test_merge_only_cli_rejects_executor_identity_that_disagrees_with_publisher_token(self):
        from unittest.mock import patch
        from io import StringIO
        import contextlib

        output = StringIO()
        with (
            patch.dict("os.environ", {
                "GITHUB_TOKEN": "central-ledger-token",
                "OPENFOOTY_MERGE_TOKEN": "dedicated-merge-token",
                "OPENFOOTY_AUDITOR_TOKEN": "dedicated-auditor-token",
                "TARGET_REPOSITORY_PUBLISHER_TOKEN": "dedicated-publisher-token",
                "OPENFOOTY_TASK_EXECUTOR_LOGIN": "stale-login",
            }, clear=True),
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as api,
            patch("openfooty_agents.coordinator.production_cycle._run_guarded_merge_reconciliation") as reconcile,
            contextlib.redirect_stdout(output),
        ):
            api.return_value.get.return_value = {"login": "actual-publisher"}
            code = main(["--reconcile-merges-only"])
        self.assertEqual(code, 2)
        self.assertIn("configured_executor_login_is_not_an_allowlisted_publisher", output.getvalue())
        reconcile.assert_not_called()



    def test_external_pr_review_intake_does_not_require_stale_ci_workflow_association(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot

        head, current_base, old_base = "d" * 40, "b" * 40, "a" * 40

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot(())
                self.saves = 0
            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha="ledger-blob")
            def save(self, snapshot, expected_blob_sha):
                self.snapshot = snapshot
                self.saves += 1
                return SimpleNamespace(snapshot=snapshot, blob_sha="new-ledger-blob")

        class API:
            def __init__(self):
                self.requests = []
            def pages(self, path):
                if path.startswith(
                    "/repos/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/"
                ) and path.endswith("/pulls?state=open&per_page=100"):
                    return [{"number": 155}]
                if path.endswith("/pulls/155/files?per_page=100"):
                    return [{"filename": "src/example.py"}]
                return []
            def get(self, path):
                if path.endswith("/branches/main"):
                    return {"commit": {"sha": current_base}}
                if path.endswith("/pulls/155"):
                    return {"state": "open", "draft": False, "merged": False, "mergeable": True,
                            "base": {"ref": "main", "sha": current_base},
                            "head": {"sha": head, "repo": {"full_name": "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"}}}
                if path.endswith(f"/commits/{head}"):
                    return {"commit": {"tree": {"sha": "c" * 40}}}
                raise AssertionError(f"Unexpected API path: {path}")
            def request(self, method, url, payload):
                self.requests.append((method, url, payload))
                return ({}, {})

        store, api = Store(), API()
        result = _register_external_review_candidates(store, api, Path("config/merge_policy.json"))
        self.assertEqual(result[0]["status"], "registered_for_independent_review")
        self.assertEqual(store.saves, 1)
        self.assertEqual(len(store.snapshot.tasks), 1)


    def test_external_pr_review_intake_updates_same_repo_branch_when_pr_base_snapshot_is_behind_main(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot

        head, current_base, stale_base = "d" * 40, "c" * 40, "b" * 40

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot(())
                self.saves = 0
            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha="ledger-blob")
            def save(self, snapshot, expected_blob_sha):
                self.snapshot = snapshot
                self.saves += 1
                return SimpleNamespace(snapshot=snapshot, blob_sha="new-ledger-blob")

        class API:
            def __init__(self):
                self.requests = []
            def pages(self, path):
                if path.startswith(
                    "/repos/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/"
                ) and path.endswith("/pulls?state=open&per_page=100"):
                    return [{"number": 155}]
                return []
            def get(self, path):
                if path.endswith("/pulls/155"):
                    return {
                        "state": "open", "draft": False, "merged": False, "mergeable": True,
                        "base": {"ref": "main", "sha": stale_base},
                        "head": {"sha": head, "repo": {"full_name": "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"}},
                    }
                if path.endswith("/branches/main"):
                    return {"commit": {"sha": current_base}}
                raise AssertionError(f"Unexpected API path: {path}")
            def request(self, method, url, payload):
                self.requests.append((method, url, payload))
                return ({}, {})

        store, api = Store(), API()
        result = _register_external_review_candidates(store, api, Path("config/merge_policy.json"))
        self.assertEqual(result[0]["status"], "base_update_requested")
        self.assertEqual(api.requests[0][0], "PUT")
        self.assertTrue(api.requests[0][1].endswith("/pulls/155/update-branch"))
        self.assertEqual(api.requests[0][2], {"expected_head_sha": head})
        self.assertEqual(store.saves, 0)
        self.assertEqual(store.snapshot.tasks, ())


    def test_external_pr_review_intake_updates_branch_whose_head_predates_the_base_tip(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot

        head, base = "d" * 40, "c" * 40

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot(())
                self.saves = 0
            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha="ledger-blob")
            def save(self, snapshot, expected_blob_sha):
                self.snapshot = snapshot
                self.saves += 1
                return SimpleNamespace(snapshot=snapshot, blob_sha="new-ledger-blob")

        class API:
            def __init__(self):
                self.requests = []
            def pages(self, path):
                if path.startswith(
                    "/repos/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/"
                ) and path.endswith("/pulls?state=open&per_page=100"):
                    return [{"number": 155}]
                return []
            def get(self, path):
                if path.endswith("/pulls/155"):
                    return {
                        "state": "open", "draft": False, "merged": False,
                        "mergeable": True, "mergeable_state": "behind",
                        "base": {"ref": "main", "sha": base},
                        "head": {"sha": head, "repo": {"full_name": "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"}},
                    }
                if path.endswith("/branches/main"):
                    return {"commit": {"sha": base}}
                raise AssertionError(f"Unexpected API path: {path}")
            def request(self, method, url, payload):
                self.requests.append((method, url, payload))
                return ({}, {})

        store, api = Store(), API()
        result = _register_external_review_candidates(store, api, Path("config/merge_policy.json"))
        self.assertEqual(result[0]["status"], "base_update_requested")
        self.assertEqual(api.requests[0][0], "PUT")
        self.assertTrue(api.requests[0][1].endswith("/pulls/155/update-branch"))
        self.assertEqual(api.requests[0][2], {"expected_head_sha": head})
        self.assertEqual(store.saves, 0)
        self.assertEqual(store.snapshot.tasks, ())

    def test_sandbox_acceptance_contract_rejects_generic_noop_assertion_and_accepts_json_round_trip(self):
        from types import SimpleNamespace

        task = SimpleNamespace(
            repository="OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox",
            work_items=(SimpleNamespace(item_id="sandbox-acceptance-tests-retry-18"),),
        )
        before = """import unittest


class AgentSandboxAcceptanceTests(unittest.TestCase):
    def test_sandbox_is_ready_for_controlled_agent_work(self):
        self.assertEqual("openfooty-agent-sandbox", "openfooty-agent-sandbox")

if __name__ == "__main__":
    unittest.main()
"""
        invalid = before.replace(
            '        self.assertEqual("openfooty-agent-sandbox", "openfooty-agent-sandbox")\n',
            '        self.assertEqual("openfooty-agent-sandbox", "openfooty-agent-sandbox")\n\n'
            '    def test_json_round_trip_preserves_nested_data(self):\n'
            '        self.assertTrue(True)\n',
        )
        valid = before.replace("import unittest\n", "import json\nimport unittest\n").replace(
            '        self.assertEqual("openfooty-agent-sandbox", "openfooty-agent-sandbox")\n',
            '        self.assertEqual("openfooty-agent-sandbox", "openfooty-agent-sandbox")\n\n'
            '    def test_json_round_trip_preserves_nested_data(self):\n'
            '        data = {"match": {"home": "A", "away": "B"}, "goals": [1, 2], "metadata": {"round": 1}}\n'
            '        encoded = json.dumps(data, sort_keys=True)\n'
            '        decoded = json.loads(encoded)\n'
            '        self.assertEqual(decoded, data)\n',
        )
        policy = json.loads(Path("config/runtime_policy.json").read_text())
        contract = select_acceptance_contract(
            load_acceptance_contracts(policy["repositories"][task.repository]),
            task.work_items,
        )
        self.assertIsNotNone(contract)
        self.assertFalse(_validate_acceptance_contract(
            contract, {"tests/test_agent_sandbox.py": before}, {"tests/test_agent_sandbox.py": invalid},
        )[0])
        self.assertTrue(_validate_acceptance_contract(
            contract, {"tests/test_agent_sandbox.py": before}, {"tests/test_agent_sandbox.py": valid},
        )[0])



class AuditorReviewReconciliationCliTests(unittest.TestCase):
    def test_review_reconciliation_cli_queues_repairs_without_provider_execution(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        import os

        output = StringIO()
        raw_policy = json.dumps(policy())
        with (
            patch.dict(os.environ, {
                "GITHUB_TOKEN": "ledger-token",
                "TARGET_REPOSITORY_READ_TOKEN": "read-token",
                "OPENFOOTY_RUNTIME_POLICY_JSON": raw_policy,
            }, clear=True),
            patch("openfooty_agents.coordinator.production_cycle.GitHubContentsLedgerStore") as store,
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI") as review_api,
            patch("openfooty_agents.coordinator.production_cycle._register_external_review_candidates") as intake,
            patch("openfooty_agents.coordinator.production_cycle.GitHubCompletionEvidenceReader") as reader,
            patch("openfooty_agents.coordinator.production_cycle.reconcile_review_once") as reconcile,
            redirect_stdout(output),
        ):
            intake.return_value = [{"pull_request": 226, "status": "registered_for_independent_review"}]
            reconcile.return_value.completed_task_ids = ()
            reconcile.return_value.pending_task_ids = ()
            reconcile.return_value.blocked_task_ids = ()
            reconcile.return_value.repair_task_ids = ("repair-123",)
            code = main(["--reconcile-reviews-only"])

        self.assertEqual(code, 0)
        store.assert_called_once_with(token="ledger-token")
        # The reconcile-only path shares one governor between the review API and
        # the evidence reader, so both reads count against one cycle budget.
        review_token, = review_api.call_args.args
        self.assertEqual(review_token, "read-token")
        self.assertIsInstance(review_api.call_args.kwargs["governor"], GitHubRequestGovernor)
        self.assertEqual(review_api.call_args.kwargs["identity_label"], "merge")
        intake.assert_called_once()
        self.assertTrue(intake.call_args.kwargs["include_merged"])
        self.assertFalse(intake.call_args.kwargs["allow_branch_update"])
        reader_token, = reader.call_args.args
        self.assertEqual(reader_token, "read-token")
        self.assertIs(reader.call_args.kwargs["governor"], review_api.call_args.kwargs["governor"])
        kwargs = reconcile.call_args.kwargs
        control_plane = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        expected_scope = tuple(sorted((REPOSITORY, control_plane)))
        self.assertEqual(kwargs["repositories"], expected_scope)
        result = json.loads(output.getvalue())
        self.assertEqual(result["repositories_scanned"], list(expected_scope))
        self.assertEqual(result["intake"], intake.return_value)
        self.assertEqual(result["repair_tasks_queued"], ["repair-123"])
        self.assertFalse(result["provider_calls_made"])
        self.assertFalse(result["task_execution_started"])

    def test_repair_only_execution_requires_controlled_runtime_policy(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        import os

        output = StringIO()
        with (
            patch.dict(os.environ, {}, clear=True),
            redirect_stdout(output),
        ):
            code = main(["--review-repairs-only"])

        self.assertEqual(code, 2)
        self.assertIn("owner_controlled_runtime_policy_required_for_review_repair_dispatch", output.getvalue())

    def test_review_reconciliation_cli_fails_closed_without_controlled_policy(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        import os

        output = StringIO()
        with (
            patch.dict(os.environ, {
                "GITHUB_TOKEN": "ledger-token",
                "TARGET_REPOSITORY_READ_TOKEN": "read-token",
            }, clear=True),
            patch("openfooty_agents.coordinator.production_cycle.reconcile_review_once") as reconcile,
            redirect_stdout(output),
        ):
            code = main(["--reconcile-reviews-only"])

        self.assertEqual(code, 2)
        self.assertIn("ledger_read_and_runtime_policy_required", output.getvalue())
        reconcile.assert_not_called()

    def test_review_reconciliation_cli_fails_closed_without_read_credential(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        import os

        output = StringIO()
        with (
            patch.dict(os.environ, {
                "GITHUB_TOKEN": "ledger-token",
                "OPENFOOTY_RUNTIME_POLICY_JSON": json.dumps(policy()),
            }, clear=True),
            patch("openfooty_agents.coordinator.production_cycle.reconcile_review_once") as reconcile,
            redirect_stdout(output),
        ):
            code = main(["--reconcile-reviews-only"])

        self.assertEqual(code, 2)
        self.assertIn("ledger_read_and_runtime_policy_required", output.getvalue())
        reconcile.assert_not_called()



class SafeReconciliationDiagnosticTests(unittest.TestCase):
    def test_preserves_only_allowlisted_github_api_reason_codes(self):
        self.assertEqual(
            _safe_reconciliation_exception_reason(
                RuntimeError("github_api_http_403_resource_not_accessible;accepted_permissions=pull_requests=write")
            ),
            "github_api_http_403_resource_not_accessible",
        )
        self.assertEqual(
            _safe_reconciliation_exception_reason(RuntimeError("github_api_transport_error")),
            "github_api_transport_error",
        )

    def test_never_exposes_arbitrary_runtime_or_value_error_messages(self):
        self.assertEqual(
            _safe_reconciliation_exception_reason(RuntimeError("token=secret raw body")),
            "",
        )
        self.assertEqual(
            _safe_reconciliation_exception_reason(ValueError("sensitive provider payload")),
            "",
        )


class ExternalReviewLedgerGenerationTests(unittest.TestCase):
    def _task(self, checkpoint, *, task_id="external-pr-review-openfooty-autonomous-agents-229",
              status=None):
        from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem
        from openfooty_agents.coordinator.review import encode_review_checkpoint, ReviewCheckpoint

        if isinstance(checkpoint, dict):
            checkpoint = encode_review_checkpoint(ReviewCheckpoint(**checkpoint))
        return Task(
            task_id=task_id,
            repository="OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents",
            title="Independent review and guarded merge for PR #229",
            priority=1,
            work_items=(WorkItem(
                item_id="review-pr-229", title="Review exact GitHub PR snapshot #229",
                paths=("openfooty_agents/coordinator/production_cycle.py",),
                acceptance_criteria=("Review exact evidence only",),
            ),),
            acceptance_criteria=("Review-only ledger record",),
            status=status or TaskStatus.AWAITING_REVIEW,
            checkpoint=checkpoint,
            role="evidence_review",
            max_attempts=1,
        )

    def _checkpoint(self, base, tree):
        return {
            "repository": "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents",
            "pull_request": 229,
            "tested_base_sha": base,
            "tested_tree_sha": tree,
            "required_checks": ("unit-tests", "offline-runtime-acceptance"),
            "auditor_logins": ("CyGhJa002",),
        }

    def test_a_record_blocked_by_moved_evidence_returns_when_the_same_checkpoint_is_live(self):
        from openfooty_agents.coordinator.ledger import LedgerSnapshot
        from openfooty_agents.coordinator.scheduler import TaskStatus

        checkpoint = self._checkpoint("a" * 40, "b" * 40)
        blocked = replace(
            self._task(checkpoint, status=TaskStatus.BLOCKED),
            last_error=(
                "PR commit parent does not match the tested review checkpoint; "
                "operator reconciliation required"
            ),
        )
        updated, changed = _append_external_review_candidate(
            LedgerSnapshot((blocked,)), self._task(checkpoint),
        )

        self.assertTrue(changed)
        self.assertEqual(len(updated.tasks), 1)
        requeued = updated.tasks[0]
        self.assertEqual(requeued.task_id, blocked.task_id)
        self.assertEqual(requeued.status, TaskStatus.AWAITING_REVIEW)
        self.assertEqual(requeued.last_error, "")
        self.assertEqual(requeued.checkpoint, blocked.checkpoint)

    def test_only_the_first_of_two_stale_blocked_generations_returns(self):
        from openfooty_agents.coordinator.ledger import LedgerSnapshot
        from openfooty_agents.coordinator.scheduler import TaskStatus

        checkpoint = self._checkpoint("a" * 40, "b" * 40)
        reason = "Published PR tree does not match the tested review checkpoint; operator"
        first = replace(
            self._task(checkpoint, status=TaskStatus.BLOCKED), last_error=reason,
        )
        second = replace(
            self._task(checkpoint, task_id=first.task_id + "-0123456789abcdef",
                       status=TaskStatus.BLOCKED),
            last_error=reason,
        )
        updated, changed = _append_external_review_candidate(
            LedgerSnapshot((first, second)), self._task(checkpoint),
        )

        self.assertTrue(changed)
        self.assertEqual(
            [task.status for task in updated.tasks],
            [TaskStatus.AWAITING_REVIEW, TaskStatus.BLOCKED],
        )

    def test_changed_live_evidence_creates_new_record_without_rewriting_blocked_history(self):
        from openfooty_agents.coordinator.ledger import LedgerSnapshot
        from openfooty_agents.coordinator.scheduler import TaskStatus
        from openfooty_agents.coordinator.review import decode_review_checkpoint

        old = self._task(self._checkpoint("a" * 40, "b" * 40), status=TaskStatus.BLOCKED)
        candidate = self._task(self._checkpoint("c" * 40, "d" * 40))
        updated, changed = _append_external_review_candidate(
            LedgerSnapshot((old,)), candidate,
        )

        self.assertTrue(changed)
        self.assertEqual(len(updated.tasks), 2)
        preserved = updated.tasks[0]
        registered = updated.tasks[1]
        self.assertEqual(preserved, old)
        self.assertEqual(preserved.status, TaskStatus.BLOCKED)
        self.assertNotEqual(registered.task_id, old.task_id)
        self.assertTrue(registered.task_id.startswith(old.task_id + "-"))
        self.assertEqual(registered.status, TaskStatus.AWAITING_REVIEW)
        self.assertEqual(
            decode_review_checkpoint(registered.checkpoint).tested_base_sha,
            "c" * 40,
        )

    def test_changed_evidence_refreshes_the_complete_review_file_scope(self):
        from openfooty_agents.coordinator.ledger import LedgerSnapshot
        from openfooty_agents.coordinator.scheduler import TaskStatus, WorkItem

        old = self._task(self._checkpoint("a" * 40, "b" * 40))
        candidate = self._task(self._checkpoint("c" * 40, "d" * 40))
        candidate = replace(
            candidate,
            work_items=(WorkItem(
                item_id="review-pr-229",
                title="Review all changed files in exact PR snapshot #229",
                paths=(
                    "openfooty_agents/coordinator/production_cycle.py",
                    "openfooty_agents/coordinator/github_checks.py",
                    "openfooty_agents/coordinator/github_merge_runtime.py",
                    "tests/test_production_cycle.py",
                    "tests/test_github_checks.py",
                    "tests/test_github_merge_runtime.py",
                ),
                acceptance_criteria=("Review every changed file",),
            ),),
        )

        updated, changed = _append_external_review_candidate(
            LedgerSnapshot((old,)), candidate,
        )

        self.assertTrue(changed)
        self.assertEqual(len(updated.tasks), 1)
        refreshed = updated.tasks[0]
        self.assertEqual(refreshed.status, TaskStatus.AWAITING_REVIEW)
        self.assertEqual(refreshed.checkpoint, candidate.checkpoint)
        self.assertEqual(refreshed.work_items, candidate.work_items)
        self.assertEqual(refreshed.title, candidate.title)
        self.assertEqual(refreshed.acceptance_criteria, candidate.acceptance_criteria)


    def test_same_checkpoint_after_blocked_history_gets_one_fresh_generation(self):
        from openfooty_agents.coordinator.ledger import LedgerSnapshot
        from openfooty_agents.coordinator.scheduler import TaskStatus

        blocked = self._task(self._checkpoint("a" * 40, "b" * 40), status=TaskStatus.BLOCKED)
        candidate = self._task(blocked.checkpoint)
        first, changed = _append_external_review_candidate(
            LedgerSnapshot((blocked,)), candidate,
        )
        second, changed_again = _append_external_review_candidate(first, candidate)

        self.assertTrue(changed)
        self.assertFalse(changed_again)
        self.assertEqual(len(second.tasks), 2)
        self.assertEqual(second.tasks[0], blocked)
        self.assertEqual(second.tasks[0].status, TaskStatus.BLOCKED)
        self.assertNotEqual(second.tasks[1].task_id, blocked.task_id)
        self.assertEqual(second.tasks[1].checkpoint, blocked.checkpoint)
        self.assertEqual(second.tasks[1].status, TaskStatus.AWAITING_REVIEW)

    def test_review_reconciliation_discovers_before_record_housekeeping(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        from unittest.mock import patch
        import os

        output = StringIO()
        calls = []
        raw_policy = json.dumps(policy())
        with (
            patch.dict(os.environ, {
                "GITHUB_TOKEN": "ledger-token",
                "TARGET_REPOSITORY_READ_TOKEN": "read-token",
                "OPENFOOTY_RUNTIME_POLICY_JSON": raw_policy,
            }, clear=True),
            patch("openfooty_agents.coordinator.production_cycle.GitHubContentsLedgerStore"),
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI"),
            patch(
                "openfooty_agents.coordinator.production_cycle._register_external_review_candidates",
                side_effect=lambda *args, **kwargs: calls.append("intake") or [],
            ),
            patch("openfooty_agents.coordinator.production_cycle.GitHubCompletionEvidenceReader"),
            patch(
                "openfooty_agents.coordinator.production_cycle.reconcile_review_once",
                side_effect=lambda *args, **kwargs: calls.append("reconcile") or SimpleNamespace(
                    completed_task_ids=(), pending_task_ids=(),
                    blocked_task_ids=(), repair_task_ids=(),
                ),
            ),
            redirect_stdout(output),
        ):
            code = main(["--reconcile-reviews-only"])

        self.assertEqual(code, 0)
        # Discovery runs first so a budget that record housekeeping exhausts
        # cannot hide a newly opened pull request for another pass.
        self.assertEqual(calls, ["intake", "reconcile"])

    def test_closed_unmerged_review_pr_requeues_only_the_scoped_repository_task(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint, reconcile_review_once
        from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem

        repository = "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"
        control_plane = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=repository, pull_request=2, tested_base_sha="a" * 40,
            tested_tree_sha="b" * 40, required_checks=("sandbox-tests",),
            auditor_logins=("CyGhJa002",),
        ))
        task = Task(
            task_id="issue-153", repository=repository,
            title="Eighteenth bounded sandbox acceptance attempt",
            priority=1,
            work_items=(WorkItem(
                item_id="sandbox-acceptance-tests-retry-18",
                title="Add nested JSON round-trip test",
                paths=("tests/test_agent_sandbox.py",),
                acceptance_criteria=("Add the required nested JSON round-trip test",),
            ),),
            acceptance_criteria=("Add the required nested JSON round-trip test",),
            status=TaskStatus.AWAITING_REVIEW, attempts=1, max_attempts=3,
            checkpoint=checkpoint,
            attempt_history=("attempt=1;failure=invalid_output",),
        )
        unrelated = replace(
            task, task_id="external-pr-review-165", repository=control_plane,
            checkpoint="", title="Unrelated control-plane review",
        )

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot((task, unrelated), ())
                self.version = 0

            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha=f"blob-{self.version}")

            def save(self, snapshot, expected_blob_sha):
                self.snapshot = snapshot
                self.version += 1
                return SimpleNamespace(snapshot=snapshot, blob_sha=f"blob-{self.version}")

        class Evidence:
            def __init__(self):
                self.calls = []

            def read(self, **kwargs):
                self.calls.append(kwargs["repository"])
                return SimpleNamespace(pr_state="closed", merged=False)

        store, evidence = Store(), Evidence()
        result = reconcile_review_once(store, evidence, repositories=(repository,))
        updated = {item.task_id: item for item in store.snapshot.tasks}
        self.assertEqual(evidence.calls, [repository])
        self.assertEqual(result.pending_task_ids, ())
        self.assertEqual(updated["issue-153"].status, TaskStatus.QUEUED)
        self.assertEqual(updated["issue-153"].attempts, 2)
        self.assertEqual(updated["issue-153"].checkpoint, "")
        self.assertIsNone(updated["issue-153"].owner)
        self.assertEqual(updated["issue-153"].attempt_history[-1], "attempt=2;failure=invalid_output")
        self.assertEqual(updated["external-pr-review-165"].status, TaskStatus.AWAITING_REVIEW)
        self.assertEqual(updated["external-pr-review-165"].checkpoint, "")




class ReconciliationCooldownFailureTests(unittest.TestCase):
    def test_intake_failure_is_reported_as_blocked(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        class Store:
            def load(self):
                return SimpleNamespace(snapshot=SimpleNamespace(tasks=()))

        publisher = make_verified_publisher_api()
        with patch(
            "openfooty_agents.coordinator.production_cycle._register_external_review_candidates",
            side_effect=RuntimeError("github_api_http_429_rate_limited"),
        ):
            result = _run_guarded_merge_reconciliation(
                Store(),
                ledger_token="ledger-token",
                target_token="merge-token",
                auditor_token="auditor-token",
                review_token="publisher-token",
                secondary_review_token="secondary-publisher-token",
                policy_path=Path("config/merge_policy.json"),
                publisher_api=publisher,
            )

        self.assertEqual(result[0]["status"], "blocked")
        self.assertEqual(result[0]["reason"], "reconciliation_intake_RuntimeError")
        self.assertEqual(result[0]["cooldown_state"], "skipped_no_state_store")


class CheckoutFailureRecordingTests(unittest.TestCase):
    def setUp(self):
        from openfooty_agents.coordinator.scheduler import TaskStatus
        self.TaskStatus = TaskStatus

    def _store(self, task):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.ledger import LedgerSnapshot

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot((task,))
                self.saves = 0
            def load(self):
                return SimpleNamespace(snapshot=self.snapshot, blob_sha=f"v{self.saves}")
            def save(self, snapshot, expected_blob_sha):
                self.snapshot = snapshot
                self.saves += 1
                return SimpleNamespace(snapshot=snapshot, blob_sha=f"v{self.saves}")
        return Store()

    def _task(self):
        from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem
        return Task(
            task_id="repair-gone", repository=sorted(ALLOWED_REPOSITORIES)[0],
            title="Repair PR #6", priority=1,
            work_items=(WorkItem(item_id="w1", title="Repair the finding", paths=("src/app.py",), acceptance_criteria=("Finding resolved",)),),
            acceptance_criteria=("Finding resolved",), max_attempts=2,
            status=TaskStatus.QUEUED, role="engineering2",
            repair_of="parent", repair_pull_request=6,
            repair_branch="agent/issue-547-dead", repair_head_sha="a" * 40,
            repair_pr_base_sha="b" * 40,
        )

    def test_checkout_failure_consumes_an_attempt(self):
        store = self._store(self._task())
        _record_checkout_failure(store, store.snapshot.tasks[0])
        recorded = store.snapshot.tasks[0]
        self.assertEqual(recorded.attempts, 1)
        self.assertIn("checkout failed", recorded.last_error)

    def test_checkout_failure_stops_after_max_attempts(self):
        task = replace(self._task(), attempts=1)
        store = self._store(task)
        _record_checkout_failure(store, store.snapshot.tasks[0])
        recorded = store.snapshot.tasks[0]
        self.assertIsNot(recorded.status, self.TaskStatus.QUEUED)
        self.assertEqual(recorded.attempts, 2)

class SafePatchAgentValueErrorTests(unittest.TestCase):
    def test_known_role_provider_configuration_error_has_specific_safe_category(self):
        from openfooty_agents.coordinator.production_cycle import _safe_patch_agent_value_error
        category, reason = _safe_patch_agent_value_error(
            ValueError("Role provider override includes an unapproved provider")
        )
        self.assertEqual(category, "unapproved_role_provider_override")
        self.assertNotIn("provider name", reason)

    def test_every_current_patch_agent_validation_message_has_a_specific_safe_category(self):
        from openfooty_agents.coordinator.production_cycle import _safe_patch_agent_value_error
        cases = {
            "Acceptance criteria are invalid or exceed bounded count/size limits": "invalid_patch_acceptance_criteria",
            "An explicit unique bounded path allowlist is required": "invalid_patch_path_allowlist",
            "Source file inputs must be strings and exactly match the task path allowlist": "patch_source_scope_mismatch",
            "Complete patch prompt exceeds the bounded request size": "patch_prompt_too_large",
        }
        for message, expected in cases.items():
            with self.subTest(message=message):
                category, reason = _safe_patch_agent_value_error(ValueError(message))
                self.assertEqual(category, expected)
                self.assertNotIn(message, reason)

    def test_unknown_value_error_does_not_leak_exception_text(self):
        from openfooty_agents.coordinator.production_cycle import _safe_patch_agent_value_error
        category, reason = _safe_patch_agent_value_error(
            ValueError("secret token=must-never-be-logged")
        )
        self.assertEqual(category, "unclassified_patch_agent_value_error")
        self.assertNotIn("secret", reason)
        self.assertNotIn("token", reason)

if __name__ == "__main__":
    unittest.main()


class DispatchBoundPolicyTests(unittest.TestCase):
    """The per-cycle dispatch bound is owner policy, never task or model text."""

    def test_bound_defaults_to_one_when_absent(self):
        parsed = load_runtime_policy(json.dumps(policy()))
        self.assertEqual(parsed["max_dispatch_per_cycle"], 1)

    def test_bound_accepts_a_bounded_raise(self):
        payload = policy()
        payload["max_dispatch_per_cycle"] = 3
        parsed = load_runtime_policy(json.dumps(payload))
        self.assertEqual(parsed["max_dispatch_per_cycle"], 3)

    def test_bound_rejects_values_outside_the_allowlist(self):
        for bound in (0, 4, True, "2", None):
            payload = policy()
            payload["max_dispatch_per_cycle"] = bound
            with self.assertRaises(RuntimeConfigurationError):
                load_runtime_policy(json.dumps(payload))


class ParallelAuditTests(unittest.TestCase):
    """Review-only runs may audit a bounded batch; merge runs stay sequential."""

    def _candidates(self, count):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus

        tasks = []
        for index in range(count):
            checkpoint = encode_review_checkpoint(ReviewCheckpoint(
                repository=REPOSITORY, pull_request=100 + index, tested_base_sha="a" * 40,
                tested_tree_sha="b" * 40, required_checks=("unit-tests",),
                auditor_logins=("trusted-auditor",),
            ))
            tasks.append(SimpleNamespace(
                task_id=f"task-{index}", status=TaskStatus.AWAITING_REVIEW, checkpoint=checkpoint,
            ))
        return SimpleNamespace(
            load=lambda: SimpleNamespace(snapshot=SimpleNamespace(tasks=tuple(tasks))),
        )

    @staticmethod
    def _registered(count):
        return [
            {"repository": REPOSITORY, "pull_request": 100 + index, "status": "already_registered"}
            for index in range(count)
        ]

    def _run(self, count, bound, allow_merge):
        from unittest.mock import patch

        policy = SimpleNamespace(enabled=False, dry_run=True, auditor_logins=("trusted-auditor",))
        review = {"status": "submitted", "decision": "approved", "head_sha": "d" * 40}
        with (
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI"),
            patch("openfooty_agents.coordinator.production_cycle._register_external_review_candidates",
                  return_value=self._registered(count)),
            patch("openfooty_agents.coordinator.production_cycle.load_merge_policy", return_value=policy),
            patch("openfooty_agents.coordinator.production_cycle._has_exact_head_auditor_approval",
                  return_value=False),
            patch("openfooty_agents.coordinator.production_cycle.audit_and_submit_review",
                  return_value=review) as audit,
            patch("openfooty_agents.coordinator.production_cycle.execute_gate"),
        ):
            result = _run_guarded_merge_reconciliation(
                self._candidates(count), ledger_token="central-ledger-token",
                target_token="publisher-token", auditor_token="independent-auditor-token",
                review_token="publisher-token", policy_path=Path("config/merge_policy.json"),
                publisher_api=make_verified_publisher_api(), allow_merge=allow_merge,
                max_parallel_audits=bound,
            )
        return result, audit

    def test_review_only_batch_audits_every_candidate_once(self):
        result, audit = self._run(3, bound=2, allow_merge=False)
        audited = [item["task_id"] for item in result if item.get("task_id")]
        self.assertEqual(sorted(audited), ["task-0", "task-1", "task-2"])
        self.assertEqual(audit.call_count, 3)
        self.assertTrue(all(
            item["status"] == "review_submitted" for item in result if item.get("task_id")
        ))
        # Every candidate is audited once; ordering is proven separately because
        # call start order is genuinely racy once two audits overlap.

    def test_review_only_batch_really_overlaps_the_audits(self):
        import threading
        import time
        from unittest.mock import patch

        policy = SimpleNamespace(enabled=False, dry_run=True, auditor_logins=("trusted-auditor",))
        state = {"now": 0, "peak": 0}
        guard = threading.Lock()

        def slow_audit(*args, **kwargs):
            with guard:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.05)
            with guard:
                state["now"] -= 1
            return {"status": "submitted", "decision": "approved", "head_sha": "d" * 40}

        with (
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI"),
            patch("openfooty_agents.coordinator.production_cycle._register_external_review_candidates",
                  return_value=self._registered(3)),
            patch("openfooty_agents.coordinator.production_cycle.load_merge_policy", return_value=policy),
            patch("openfooty_agents.coordinator.production_cycle._has_exact_head_auditor_approval",
                  return_value=False),
            patch("openfooty_agents.coordinator.production_cycle.audit_and_submit_review",
                  side_effect=slow_audit),
            patch("openfooty_agents.coordinator.production_cycle.execute_gate"),
        ):
            _run_guarded_merge_reconciliation(
                self._candidates(3), ledger_token="central-ledger-token",
                target_token="publisher-token", auditor_token="independent-auditor-token",
                review_token="publisher-token", policy_path=Path("config/merge_policy.json"),
                publisher_api=make_verified_publisher_api(), allow_merge=False,
                max_parallel_audits=2,
            )
        self.assertEqual(state["peak"], 2, "two audits should overlap, never three")

    def test_merge_reconciliation_ignores_the_audit_bound(self):
        import threading
        from unittest.mock import patch

        policy = SimpleNamespace(enabled=True, dry_run=False, auditor_logins=("trusted-auditor",))
        state = {"now": 0, "peak": 0}
        guard = threading.Lock()

        def gate(*args, **kwargs):
            with guard:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.03)
            with guard:
                state["now"] -= 1
            return {"decision": {"decision": {"eligible": True}}, "merged": True}

        with (
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI"),
            patch("openfooty_agents.coordinator.production_cycle._register_external_review_candidates",
                  return_value=self._registered(3)),
            patch("openfooty_agents.coordinator.production_cycle.load_merge_policy", return_value=policy),
            patch("openfooty_agents.coordinator.production_cycle._has_exact_head_auditor_approval",
                  return_value=True),
            patch("openfooty_agents.coordinator.production_cycle.audit_and_submit_review"),
            patch("openfooty_agents.coordinator.production_cycle.execute_gate", side_effect=gate),
        ):
            _run_guarded_merge_reconciliation(
                self._candidates(3), ledger_token="central-ledger-token",
                target_token="target-token", auditor_token="independent-auditor-token",
                review_token="publisher-token", policy_path=Path("config/merge_policy.json"),
                publisher_api=make_verified_publisher_api(), allow_merge=True,
                max_parallel_audits=3,
            )
        self.assertEqual(state["peak"], 1, "two merges must never be in flight together")

    def test_audit_bound_outside_the_allowlist_is_rejected(self):
        from unittest.mock import patch

        for bound in (0, 4, True, "2"):
            with (
                patch("openfooty_agents.coordinator.production_cycle.GitHubAPI"),
                self.assertRaises(ValueError),
            ):
                _run_guarded_merge_reconciliation(
                    self._candidates(1), ledger_token="central-ledger-token",
                    target_token="publisher-token", auditor_token="independent-auditor-token",
                    review_token="publisher-token", policy_path=Path("config/merge_policy.json"),
                    publisher_api=make_verified_publisher_api(), allow_merge=False,
                    max_parallel_audits=bound,
                )


class BoundedMapTests(unittest.TestCase):
    """_map_bounded keeps input order and never exceeds the bound."""

    def test_results_keep_input_order_even_when_later_items_finish_first(self):
        from openfooty_agents.coordinator.production_cycle import _map_bounded

        def slowest_first(item):
            time.sleep(0.03 * (5 - item))
            return item

        self.assertEqual(list(_map_bounded(slowest_first, range(5), 3)), [0, 1, 2, 3, 4])

    def test_at_most_bound_calls_run_at_once(self):
        from openfooty_agents.coordinator.production_cycle import _map_bounded

        state = {"now": 0, "peak": 0}
        guard = threading.Lock()

        def tracked(item):
            with guard:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.02)
            with guard:
                state["now"] -= 1
            return item

        self.assertEqual(list(_map_bounded(tracked, range(9), 3)), list(range(9)))
        self.assertEqual(state["peak"], 3)

    def test_a_bound_of_one_runs_serially(self):
        from openfooty_agents.coordinator.production_cycle import _map_bounded

        self.assertEqual(list(_map_bounded(lambda item: item * 2, range(4), 1)), [0, 2, 4, 6])


class AuditBoundPolicyTests(unittest.TestCase):
    def test_bound_defaults_to_one_and_accepts_a_bounded_raise(self):
        parsed = load_runtime_policy(json.dumps(policy()))
        self.assertEqual(parsed["max_parallel_audits"], 1)
        payload = policy()
        payload["max_parallel_audits"] = 2
        self.assertEqual(load_runtime_policy(json.dumps(payload))["max_parallel_audits"], 2)

    def test_bound_rejects_values_outside_the_allowlist(self):
        for bound in (0, 4, True, "2", None):
            payload = policy()
            payload["max_parallel_audits"] = bound
            with self.assertRaises(RuntimeConfigurationError):
                load_runtime_policy(json.dumps(payload))

    def test_review_bound_defaults_to_one_and_rejects_values_outside_the_allowlist(self):
        self.assertEqual(load_runtime_policy(json.dumps(policy()))["max_parallel_reviews"], 1)
        accepted = policy()
        accepted["max_parallel_reviews"] = 3
        self.assertEqual(load_runtime_policy(json.dumps(accepted))["max_parallel_reviews"], 3)
        for bound in (0, 4, True, "2", None):
            payload = policy()
            payload["max_parallel_reviews"] = bound
            with self.assertRaises(RuntimeConfigurationError):
                load_runtime_policy(json.dumps(payload))


class TaskOutcomeReportingTests(unittest.TestCase):
    """The submitter learns the outcome; the report is idempotent and bounded."""

    class API:
        def __init__(self, issues=None, comments=None, fail=()):
            self.issues = issues or {}
            self.comments = comments or {}
            self.fail = set(fail)
            self.calls = []

        def get(self, path):
            if path in self.fail:
                raise RuntimeError("boom")
            number = path.rsplit("/", 1)[-1]
            return self.issues.get(number, {"state": "open"})

        def pages(self, path):
            number = path.split("/issues/", 1)[1].split("/", 1)[0]
            return self.comments.get(number, [])

        def request(self, method, url, payload=None):
            if url in self.fail:
                raise RuntimeError("boom")
            self.calls.append((method, url, payload))
            return {}

    @staticmethod
    def task(task_id, status, checkpoint=""):
        from openfooty_agents.coordinator.scheduler import TaskStatus
        return SimpleNamespace(
            task_id=task_id, status=TaskStatus(task_id and status), checkpoint=checkpoint,
        )

    def test_a_completed_task_is_reported_once_and_its_issue_closed(self):
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint

        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=REPOSITORY, pull_request=10,
            tested_base_sha="a" * 40, tested_tree_sha="b" * 40,
            required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
        ))
        api = self.API()
        snapshot = SimpleNamespace(tasks=(self.task("issue-774", "completed", checkpoint),))
        results = _report_completed_task_outcomes(api, snapshot, "owner/control")
        self.assertEqual(results[0]["status"], "reported")
        self.assertEqual(results[0]["pull_request"], REPOSITORY + "#10")
        methods = [call[0] for call in api.calls]
        self.assertEqual(methods, ["POST", "PATCH"])
        self.assertIn("issue-774", api.calls[0][2]["body"])
        self.assertIn(REPOSITORY + "#10", api.calls[0][2]["body"])
        self.assertEqual(api.calls[1][2], {"state": "closed", "state_reason": "completed"})

    def test_an_already_reported_issue_is_left_alone(self):
        from openfooty_agents.coordinator.production_cycle import _TASK_OUTCOME_MARKER

        api = self.API(comments={"774": [{"body": _TASK_OUTCOME_MARKER + "\n\nTask `issue-774` completed."}]})
        snapshot = SimpleNamespace(tasks=(self.task("issue-774", "completed"),))
        self.assertEqual(_report_completed_task_outcomes(api, snapshot, "owner/control"), [])
        self.assertEqual(api.calls, [])

    def test_a_closed_issue_and_unfinished_tasks_are_skipped(self):
        api = self.API(issues={"774": {"state": "closed"}})
        snapshot = SimpleNamespace(tasks=(
            self.task("issue-774", "completed"),
            self.task("issue-775", "failed"),
            self.task("external-pr-review-repo-9", "completed"),
        ))
        self.assertEqual(_report_completed_task_outcomes(api, snapshot, "owner/control"), [])
        self.assertEqual(api.calls, [])

    def test_a_report_failure_is_recorded_and_does_not_raise(self):
        api = self.API(fail={"/repos/owner/control/issues/774"})
        snapshot = SimpleNamespace(tasks=(self.task("issue-774", "completed"),))
        results = _report_completed_task_outcomes(api, snapshot, "owner/control")
        self.assertEqual(results[0]["status"], "report_failed")
        self.assertEqual(results[0]["reason"], "RuntimeError")

    def test_reports_are_bounded_per_cycle(self):
        api = self.API()
        snapshot = SimpleNamespace(tasks=tuple(
            self.task(f"issue-{700 + index}", "completed") for index in range(9)
        ))
        results = _report_completed_task_outcomes(api, snapshot, "owner/control", limit=2)
        self.assertEqual(len(results), 2)

    def test_a_missing_repository_name_is_not_guessed(self):
        api = self.API()
        snapshot = SimpleNamespace(tasks=(self.task("issue-774", "completed"),))
        self.assertEqual(_report_completed_task_outcomes(api, snapshot, ""), [])
        self.assertEqual(api.calls, [])

class ReviewQueueInvariantTests(unittest.TestCase):
    """A pull request with a record is not a lost registration."""

    def _run(self, last_error, pull_request=77):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus

        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=REPOSITORY, pull_request=pull_request,
            tested_base_sha="a" * 40, tested_tree_sha="b" * 40,
            required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
        ))
        task = SimpleNamespace(
            task_id="task-blocked", repository=REPOSITORY,
            status=TaskStatus.BLOCKED,
            checkpoint=checkpoint, last_error=last_error,
        )
        store = SimpleNamespace(load=lambda: SimpleNamespace(snapshot=SimpleNamespace(tasks=(task,))))
        with (
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI"),
            patch(
                "openfooty_agents.coordinator.production_cycle._register_external_review_candidates",
                return_value=[{
                    "repository": REPOSITORY, "pull_request": pull_request,
                    "status": "already_registered",
                }],
            ),
        ):
            return _run_guarded_merge_reconciliation(
                store, ledger_token="central-ledger-token", target_token="target-token",
                auditor_token="independent-auditor-token",
                policy_path=Path("config/merge_policy.json"),
                publisher_api=make_verified_publisher_api(),
            )

    def test_a_block_that_clears_itself_does_not_fail_the_run(self):
        decisions = self._run(
            "PR commit parent does not match the tested review checkpoint: "
            "head does not descend from the recorded base",
        )
        self.assertNotIn(
            "review_queue_invariant_violation",
            [item.get("reason") for item in decisions],
        )
        scan = next(item for item in decisions if item.get("status") == "review_queue_scan")
        self.assertEqual(scan["eligible_open_pr_count"], 1)
        self.assertEqual(scan["ledger_candidate_count"], 0)

    def test_a_block_that_needs_the_repair_lane_still_fails_the_run(self):
        decisions = self._run("Acceptance criteria not met: no rollout note")
        self.assertIn(
            "review_queue_invariant_violation",
            [item.get("reason") for item in decisions],
        )

    def test_an_open_pull_request_without_any_record_still_fails_the_run(self):
        from types import SimpleNamespace

        store = SimpleNamespace(load=lambda: SimpleNamespace(snapshot=SimpleNamespace(tasks=())))
        with (
            patch("openfooty_agents.coordinator.production_cycle.GitHubAPI"),
            patch(
                "openfooty_agents.coordinator.production_cycle._register_external_review_candidates",
                return_value=[{
                    "repository": REPOSITORY, "pull_request": 78,
                    "status": "registered_for_independent_review",
                }],
            ),
        ):
            decisions = _run_guarded_merge_reconciliation(
                store, ledger_token="central-ledger-token", target_token="target-token",
                auditor_token="independent-auditor-token",
                policy_path=Path("config/merge_policy.json"),
                publisher_api=make_verified_publisher_api(),
            )
        self.assertIn(
            "review_queue_invariant_violation",
            [item.get("reason") for item in decisions],
        )


class ProducedTaskCriteriaTests(unittest.TestCase):
    """The auditor judges a change against the task that asked for it."""

    def test_the_producing_task_supplies_the_criteria_not_the_review_record(self):
        from openfooty_agents.coordinator.review import (
            REVIEW_ROLE, ReviewCheckpoint, encode_review_checkpoint,
        )

        def checkpoint(pull_request):
            return encode_review_checkpoint(ReviewCheckpoint(
                repository=REPOSITORY, pull_request=pull_request,
                tested_base_sha="a" * 40, tested_tree_sha="b" * 40,
                required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
            ))

        snapshot = SimpleNamespace(tasks=(
            SimpleNamespace(
                task_id="issue-1", role="engineering", checkpoint=checkpoint(10),
                acceptance_criteria=("only the test file changes", "the suite passes"),
            ),
            SimpleNamespace(
                task_id="external-pr-review-repo-10", role=REVIEW_ROLE,
                checkpoint=checkpoint(10),
                acceptance_criteria=("this is a review-only ledger record",),
            ),
            SimpleNamespace(
                task_id="issue-2", role="engineering", checkpoint="",
                acceptance_criteria=("unrelated work",),
            ),
        ))
        mapping = _produced_task_criteria(snapshot)
        self.assertEqual(
            mapping, {(REPOSITORY, 10): ("only the test file changes", "the suite passes")},
        )

    def test_a_malformed_checkpoint_is_skipped(self):
        snapshot = SimpleNamespace(tasks=(
            SimpleNamespace(
                task_id="issue-3", role="engineering", checkpoint="not-a-checkpoint",
                acceptance_criteria=("criterion",),
            ),
        ))
        self.assertEqual(_produced_task_criteria(snapshot), {})
