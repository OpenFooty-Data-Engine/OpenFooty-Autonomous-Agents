from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import unittest
import time
from threading import Barrier, Lock, Thread

from openfooty_agents.coordinator.completion import CheckEvidence, CompletionEvidence, IndependentReview
from openfooty_agents.coordinator.ledger import LedgerConflictError, LedgerSnapshot, claim_task, decode_snapshot, encode_snapshot
from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem, attach_reconnaissance
from openfooty_agents.coordinator.worker import (
    ExecutionOutcome, LeaseHeartbeatExecutor, dispatch_once,
)
from openfooty_agents.providers.routing import FailureKind
from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint, reconcile_review_once


NOW = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
SCAN = "a" * 64
SCAN_BASE = "b" * 40


def valid_completion():
    head = "b" * 40
    tree = "c" * 40
    return CompletionEvidence(
        repository="OpenFooty-Data-Engine/football-prediction-app",
        pull_request=42, pr_state="open", is_draft=False, merged=False,
        author_id="engineering-1", pr_head_sha=head, tested_base_sha="a" * 40,
        tested_tree_sha=tree, published_tree_sha=tree,
        required_checks=("unit-tests", "handoff-action-smoke"),
        check_runs=(CheckEvidence("unit-tests", head, "completed", "success"),
                    CheckEvidence("handoff-action-smoke", head, "completed", "success")),
        independent_review=IndependentReview("trusted-auditor", "auditor", head, "approved"),
    )


class MemoryStore:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.blob_sha = "v1"
        self.saves = 0

    def load(self):
        return type("Version", (), {"snapshot": self.snapshot, "blob_sha": self.blob_sha})()

    def save(self, snapshot, expected_blob_sha):
        if expected_blob_sha != self.blob_sha:
            raise LedgerConflictError("CAS conflict")
        self.snapshot = decode_snapshot(encode_snapshot(snapshot))
        self.saves += 1
        self.blob_sha = f"v{self.saves + 1}"
        return self.load()


def queued_task():
    task = Task(
        task_id="task-1",
        repository="OpenFooty-Data-Engine/football-prediction-app",
        title="Small bounded task",
        priority=1,
        work_items=(WorkItem("item-1", "Inspect one module", ("module.py",), ("Tests pass",)),),
        acceptance_criteria=("Verified result",),
    )
    return attach_reconnaissance(task, SCAN, SCAN_BASE)


class DispatchOnceTests(unittest.TestCase):
    def test_dispatch_repository_filter_leaves_other_repositories_untouched(self):
        outside = queued_task()
        sandbox = replace(
            queued_task(),
            task_id="sandbox-task",
            repository="OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox",
        )
        store = MemoryStore(LedgerSnapshot((outside, sandbox)))
        dispatched = []

        result = dispatch_once(
            store,
            lambda selected: (
                dispatched.append(selected.task_id)
                or ExecutionOutcome(False, FailureKind.TRANSIENT)
            ),
            owner="sandbox-worker", now=NOW, clock=lambda: NOW,
            execution_repositories=("OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox",),
        )

        self.assertEqual(dispatched, ["sandbox-task"])
        self.assertEqual(result.status, "queued")
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.QUEUED)
        self.assertEqual(store.snapshot.tasks[0].attempts, 0)
        self.assertEqual(store.snapshot.tasks[1].attempts, 1)


    def test_dispatch_respects_paths_locked_by_an_active_task(self):
        active = claim_task(
            LedgerSnapshot((queued_task(),)), "task-1", "worker-b", NOW, 300,
        )
        conflicting = Task(
            task_id="task-2",
            repository="OpenFooty-Data-Engine/football-prediction-app",
            title="Conflicting task",
            priority=2,
            work_items=(WorkItem("item-2", "Edit same module", ("module.py",), ("Tests pass",)),),
            acceptance_criteria=("Verified result",),
        )
        conflicting = attach_reconnaissance(conflicting, SCAN, SCAN_BASE)
        store = MemoryStore(LedgerSnapshot(
            active.tasks + (conflicting,), active.claims,
        ))
        result = dispatch_once(
            store, lambda _: self.fail("conflicting path must remain locked"),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "idle")

    def test_development_and_repair_dispatch_use_disjoint_queues(self):
        original = queued_task()
        repair = replace(
            queued_task(), task_id="repair-1", repair_of=original.task_id,
            role="engineering2",
        )
        store = MemoryStore(LedgerSnapshot((original, repair)))
        calls = []

        def execute(selected):
            calls.append((selected.task_id, selected.role))
            return ExecutionOutcome(True, completion=valid_completion())

        development = dispatch_once(
            store, execute, owner="engineering-1", now=NOW,
            clock=lambda: NOW, repair_only=False,
        )
        self.assertEqual(development.task_id, "task-1")
        self.assertEqual(calls, [("task-1", "engineering")])

        reviewer_repair = dispatch_once(
            store, execute, owner="engineering-2", now=NOW,
            clock=lambda: NOW, repair_only=True,
        )
        self.assertEqual(reviewer_repair.task_id, "repair-1")
        self.assertEqual(calls[1], ("repair-1", "engineering2"))

    def test_cas_conflict_reselects_next_task_after_another_worker_claims_first(self):
        first = queued_task()
        second = Task(
            task_id="task-2", repository=first.repository, title="Independent task",
            priority=2,
            work_items=(WorkItem("item-2", "Edit a different module", ("other.py",), ("Tests pass",)),),
            acceptance_criteria=("Verified result",),
        )
        second = attach_reconnaissance(second, SCAN, SCAN_BASE)
        initial = LedgerSnapshot((first, second))
        other_worker_snapshot = claim_task(initial, "task-1", "worker-b", NOW, 300)

        class ConflictOnceStore(MemoryStore):
            def __init__(self):
                super().__init__(initial)
                self.conflicted = False
            def save(self, snapshot, expected_blob_sha):
                if not self.conflicted:
                    self.conflicted = True
                    self.snapshot = other_worker_snapshot
                    self.blob_sha = "external-v2"
                    raise LedgerConflictError("CAS conflict")
                return super().save(snapshot, expected_blob_sha)

        store = ConflictOnceStore()
        executed = []
        result = dispatch_once(
            store,
            lambda selected: (executed.append(selected.task_id) or ExecutionOutcome(True, completion=valid_completion())),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(executed, ["task-2"])
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.RUNNING)
        self.assertEqual(store.snapshot.claims[0].owner, "worker-b")
        self.assertEqual(store.snapshot.tasks[1].status, TaskStatus.COMPLETED)

    def test_heartbeat_retries_cas_conflict_and_preserves_other_worker_update(self):
        first = queued_task()
        second = Task(
            task_id="task-2", repository="OpenFooty-Data-Engine/football-prediction-app",
            title="Independent task", priority=2,
            work_items=(WorkItem("item-2", "Edit another module", ("other.py",), ("Tests pass",)),),
            acceptance_criteria=("Verified result",),
        )
        second = attach_reconnaissance(second, SCAN, SCAN_BASE)
        class ConflictOnceHeartbeatStore(MemoryStore):
            def __init__(self):
                super().__init__(LedgerSnapshot((first, second)))
                self.conflicted = False
            def save(self, snapshot, expected_blob_sha):
                if self.saves >= 1 and snapshot.claims and not self.conflicted:
                    self.conflicted = True
                    changed = replace(self.snapshot.tasks[1], last_error="concurrent update")
                    self.snapshot = LedgerSnapshot((self.snapshot.tasks[0], changed), self.snapshot.claims)
                    self.blob_sha = "external-v2"
                    raise LedgerConflictError("CAS conflict")
                return super().save(snapshot, expected_blob_sha)

        store = ConflictOnceHeartbeatStore()
        def executor(_):
            time.sleep(1.2)
            return ExecutionOutcome(True, completion=valid_completion())
        now = datetime.now(timezone.utc)
        result = dispatch_once(
            store, executor, owner="worker-a", now=now,
            lease_seconds=4, heartbeat_interval_seconds=1,
        )
        self.assertEqual(result.status, "completed")
        self.assertTrue(store.conflicted)
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.COMPLETED)
        self.assertEqual(store.snapshot.tasks[1].last_error, "concurrent update")

    def test_settlement_retries_cas_conflict_without_overwriting_concurrent_update(self):
        first = queued_task()
        second = Task(
            task_id="task-2", repository="OpenFooty-Data-Engine/football-prediction-app",
            title="Independent task", priority=2,
            work_items=(WorkItem("item-2", "Edit another module", ("other.py",), ("Tests pass",)),),
            acceptance_criteria=("Verified result",),
        )
        second = attach_reconnaissance(second, SCAN, SCAN_BASE)
        class ConflictOnceSettlementStore(MemoryStore):
            def __init__(self):
                super().__init__(LedgerSnapshot((first, second)))
                self.conflicted = False
            def save(self, snapshot, expected_blob_sha):
                if (self.saves >= 1 and snapshot.tasks[0].status is TaskStatus.COMPLETED
                    and not self.conflicted):
                    self.conflicted = True
                    changed = replace(self.snapshot.tasks[1], last_error="concurrent settlement")
                    self.snapshot = LedgerSnapshot((self.snapshot.tasks[0], changed), self.snapshot.claims)
                    self.blob_sha = "external-v2"
                    raise LedgerConflictError("CAS conflict")
                return super().save(snapshot, expected_blob_sha)

        store = ConflictOnceSettlementStore()
        result = dispatch_once(
            store,
            lambda _: ExecutionOutcome(True, completion=valid_completion()),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "completed")
        self.assertTrue(store.conflicted)
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.COMPLETED)
        self.assertEqual(store.snapshot.tasks[1].last_error, "concurrent settlement")

    def test_two_workers_execute_non_conflicting_tasks_concurrently(self):
        first = queued_task()
        second = Task(
            task_id="task-2",
            repository=first.repository,
            title="Independent concurrent task",
            priority=2,
            work_items=(WorkItem("item-2", "Edit a separate module", ("other.py",), ("Tests pass",)),),
            acceptance_criteria=("Verified result",),
        )
        second = attach_reconnaissance(second, SCAN, SCAN_BASE)

        class ConcurrentMemoryStore(MemoryStore):
            def __init__(self, snapshot):
                super().__init__(snapshot)
                self.lock = Lock()

            def load(self):
                with self.lock:
                    return type("Version", (), {
                        "snapshot": self.snapshot,
                        "blob_sha": self.blob_sha,
                    })()

            def save(self, snapshot, expected_blob_sha):
                with self.lock:
                    if expected_blob_sha != self.blob_sha:
                        raise LedgerConflictError("CAS conflict")
                    self.snapshot = decode_snapshot(encode_snapshot(snapshot))
                    self.saves += 1
                    self.blob_sha = f"v{self.saves + 1}"
                    return type("Version", (), {
                        "snapshot": self.snapshot,
                        "blob_sha": self.blob_sha,
                    })()

        store = ConcurrentMemoryStore(LedgerSnapshot((first, second)))
        both_workers_started = Barrier(2)
        active_lock = Lock()
        active = 0
        peak_active = 0
        executed = []

        def executor(task):
            nonlocal active, peak_active
            with active_lock:
                active += 1
                peak_active = max(peak_active, active)
                executed.append(task.task_id)
            try:
                both_workers_started.wait(timeout=5)
            finally:
                with active_lock:
                    active -= 1
            checkpoint = encode_review_checkpoint(ReviewCheckpoint(
                repository=task.repository,
                pull_request=42 if task.task_id == "task-1" else 43,
                tested_base_sha="a" * 40,
                tested_tree_sha="c" * 40,
                required_checks=("unit-tests",),
                auditor_logins=("trusted-auditor",),
            ))
            return ExecutionOutcome(False, awaiting_review=True, checkpoint=checkpoint)

        results = []
        failures = []

        def run_worker(owner):
            try:
                results.append(dispatch_once(
                    store, executor, owner=owner, now=NOW, clock=lambda: NOW,
                ))
            except Exception as exc:  # noqa: BLE001 - assert worker isolation in test
                failures.append(type(exc).__name__)

        workers = (
            Thread(target=run_worker, args=("worker-a",)),
            Thread(target=run_worker, args=("worker-b",)),
        )
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=8)

        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertFalse(failures)
        self.assertEqual(peak_active, 2)
        self.assertCountEqual(executed, ["task-1", "task-2"])
        self.assertCountEqual([result.status for result in results], ["awaiting_review", "awaiting_review"])
        self.assertTrue(all(task.status is TaskStatus.AWAITING_REVIEW for task in store.snapshot.tasks))
        self.assertFalse(store.snapshot.claims)

    def test_dispatches_and_persists_success(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        called = []
        result = dispatch_once(
            store, lambda task: (called.append(task.task_id) or ExecutionOutcome(True, completion=valid_completion())),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(called, ["task-1"])
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.COMPLETED)
        self.assertFalse(store.snapshot.claims)

    def test_success_without_completion_evidence_is_requeued(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        result = dispatch_once(store, lambda task: ExecutionOutcome(True), owner="worker-a", now=NOW, clock=lambda: NOW)
        self.assertEqual(result.status, "queued")
        self.assertNotEqual(store.snapshot.tasks[0].status, TaskStatus.COMPLETED)

    def test_published_pr_waits_for_review_then_reconciles_exact_head(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository="OpenFooty-Data-Engine/football-prediction-app",
            pull_request=42, tested_base_sha="a" * 40, tested_tree_sha="c" * 40,
            required_checks=("unit-tests", "handoff-action-smoke"),
            auditor_logins=("trusted-auditor",),
        ))
        dispatched = dispatch_once(
            store, lambda task: ExecutionOutcome(False, awaiting_review=True, checkpoint=checkpoint),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(dispatched.status, "awaiting_review")
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.AWAITING_REVIEW)
        self.assertEqual(store.snapshot.tasks[0].pull_request, 42)
        self.assertFalse(store.snapshot.claims)

        class Reader:
            def read(self, **kwargs):
                return valid_completion()

        reconciled = reconcile_review_once(store, Reader())
        self.assertEqual(reconciled.completed_task_ids, ("task-1",))
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.COMPLETED)
        self.assertEqual(store.snapshot.tasks[0].checkpoint, checkpoint)

    def test_review_reconciliation_accepts_exact_head_already_merged_pr(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository="OpenFooty-Data-Engine/football-prediction-app",
            pull_request=42, tested_base_sha="a" * 40, tested_tree_sha="c" * 40,
            required_checks=("unit-tests", "handoff-action-smoke"),
            auditor_logins=("trusted-auditor",),
        ))
        dispatch_once(
            store, lambda task: ExecutionOutcome(False, awaiting_review=True, checkpoint=checkpoint),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        evidence = replace(valid_completion(), pr_state="closed", merged=True)
        class Reader:
            def read(self, **kwargs):
                return evidence
        reconciled = reconcile_review_once(store, Reader())
        self.assertEqual(reconciled.completed_task_ids, ("task-1",))
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.COMPLETED)

    def test_review_reconciliation_keeps_task_pending_without_approval(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository="OpenFooty-Data-Engine/football-prediction-app",
            pull_request=42, tested_base_sha="a" * 40, tested_tree_sha="c" * 40,
            required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
        ))
        dispatch_once(
            store, lambda task: ExecutionOutcome(False, awaiting_review=True, checkpoint=checkpoint),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        evidence = replace(valid_completion(),
            independent_review=IndependentReview("", "", "", ""))
        class Reader:
            def read(self, **kwargs):
                return evidence
        reconciled = reconcile_review_once(store, Reader())
        self.assertEqual(reconciled.pending_task_ids, ("task-1",))
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.AWAITING_REVIEW)

    def test_review_reconciliation_rejects_checkpoint_evidence_mismatches(self):
        checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository="OpenFooty-Data-Engine/football-prediction-app",
            pull_request=42, tested_base_sha="a" * 40, tested_tree_sha="c" * 40,
            required_checks=("unit-tests", "handoff-action-smoke"),
            auditor_logins=("trusted-auditor",),
        ))
        mutations = (
            {"repository": "OpenFooty-Data-Engine/other-repo"},
            {"pull_request": 43},
            {"tested_base_sha": "d" * 40},
            {"tested_tree_sha": "e" * 40},
            {"required_checks": ("unit-tests",)},
            {"independent_review": IndependentReview("untrusted-reviewer", "auditor", "b" * 40, "approved")},
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                store = MemoryStore(LedgerSnapshot((queued_task(),)))
                dispatch_once(
                    store, lambda task: ExecutionOutcome(False, awaiting_review=True, checkpoint=checkpoint),
                    owner="worker-a", now=NOW, clock=lambda: NOW,
                )
                evidence = replace(valid_completion(), **mutation)
                class Reader:
                    def read(self, **kwargs):
                        return evidence
                reconciled = reconcile_review_once(store, Reader())
                self.assertEqual(reconciled.pending_task_ids, ("task-1",))
                self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.AWAITING_REVIEW)

    def test_transient_failure_is_requeued_with_bounded_attempt(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        result = dispatch_once(
            store,
            lambda task: ExecutionOutcome(False, FailureKind.TRANSIENT, "temporary outage"),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "queued")
        self.assertEqual(store.snapshot.tasks[0].attempts, 1)
        self.assertFalse(store.snapshot.claims)

    def test_quota_failure_blocks_instead_of_retrying(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        result = dispatch_once(
            store,
            lambda task: ExecutionOutcome(False, FailureKind.QUOTA_EXHAUSTED, "quota"),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "blocked")
        self.assertFalse(store.snapshot.claims)


    def test_dispatch_renews_lease_while_executor_is_running(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        observed = []
        def long_task(task):
            time.sleep(1.2)
            active = next((claim for claim in store.snapshot.claims if claim.task_id == task.task_id), None)
            observed.append(active)
            return ExecutionOutcome(True, completion=valid_completion())
        now = datetime.now(timezone.utc)
        lease_seconds = 2
        result = dispatch_once(
            store, long_task, owner="worker-a", now=now,
            lease_seconds=lease_seconds, heartbeat_interval_seconds=1,
        )
        self.assertEqual(result.status, "completed")
        self.assertIsNotNone(observed[0])
        self.assertGreater(
            datetime.fromisoformat(observed[0].expires_at),
            now + timedelta(seconds=2),
        )
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.COMPLETED)

    def test_heartbeat_failure_prevents_success_settlement(self):
        class FailingHeartbeatStore(MemoryStore):
            def __init__(self, snapshot):
                super().__init__(snapshot)
                self.renewal_attempted = False
            def save(self, snapshot, expected_blob_sha):
                if snapshot.claims and self.saves >= 1:
                    self.renewal_attempted = True
                    raise RuntimeError("CAS conflict")
                return super().save(snapshot, expected_blob_sha)

        store = FailingHeartbeatStore(LedgerSnapshot((queued_task(),)))
        def executor(_):
            time.sleep(1.2)
            return ExecutionOutcome(True)
        now = datetime.now(timezone.utc)
        result = dispatch_once(
            store, executor, owner="worker-a", now=now, lease_seconds=2,
            heartbeat_interval_seconds=1,
        )
        self.assertTrue(store.renewal_attempted)
        self.assertNotEqual(result.status, "completed")

    def test_heartbeat_configuration_requires_interval_shorter_than_lease(self):
        with self.assertRaises(ValueError):
            LeaseHeartbeatExecutor(
                MemoryStore(LedgerSnapshot((queued_task(),))),
                lambda task: ExecutionOutcome(True),
                owner="worker-a", lease_seconds=10,
                heartbeat_interval_seconds=10,
            )

    def test_task_without_reconnaissance_is_not_dispatched(self):
        task = Task(
            task_id="task-2",
            repository="OpenFooty-Data-Engine/football-prediction-app",
            title="Needs scan",
            priority=1,
            work_items=(WorkItem("item-2", "Inspect", ("other.py",), ("Evidence",)),),
            acceptance_criteria=("Verified",),
        )
        store = MemoryStore(LedgerSnapshot((task,)))
        result = dispatch_once(
            store, lambda _: self.fail("executor must not run"),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "idle")
        self.assertEqual(store.saves, 0)

    def test_fixed_executor_diagnostic_is_preserved_for_operator_recovery(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        result = dispatch_once(
            store,
            lambda task: ExecutionOutcome(
                False, FailureKind.INVALID_OUTPUT,
                "Model proposal did not satisfy the strict patch contract",
            ),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "queued")
        self.assertEqual(
            store.snapshot.tasks[0].last_error,
            "Model proposal did not satisfy the strict patch contract",
        )

    def test_sandbox_semantic_and_source_validation_diagnostics_are_preserved(self):
        messages = (
            "Patch did not satisfy the deterministic sandbox acceptance criteria after bounded repair attempts",
            "A scoped source file is not a bounded regular text file",
        )
        for message in messages:
            with self.subTest(message=message):
                store = MemoryStore(LedgerSnapshot((queued_task(),)))
                result = dispatch_once(
                    store,
                    lambda task, message=message: ExecutionOutcome(
                        False, FailureKind.INVALID_OUTPUT, message,
                    ),
                    owner="worker-a", now=NOW, clock=lambda: NOW,
                )
                self.assertEqual(result.status, "queued")
                self.assertEqual(store.snapshot.tasks[0].last_error, message)

    def test_safe_patch_contract_diagnostic_is_preserved(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        message = "Model proposal rejected by patch contract: Model response must be one JSON object"
        result = dispatch_once(
            store,
            lambda task: ExecutionOutcome(False, FailureKind.INVALID_OUTPUT, message),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "queued")
        self.assertEqual(store.snapshot.tasks[0].last_error, message)

    def test_allowlisted_patch_agent_configuration_category_is_preserved(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        message = (
            "Patch generation rejected a fixed configuration or input contract "
            "(category=unapproved_role_provider_override)"
        )
        result = dispatch_once(
            store,
            lambda task: ExecutionOutcome(False, FailureKind.CONFIGURATION, message),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "blocked")
        self.assertEqual(store.snapshot.tasks[0].last_error, message)

    def test_unrecognized_patch_agent_category_is_not_persisted(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        message = (
            "Patch generation rejected a fixed configuration or input contract "
            "(category=secret_token_value)"
        )
        result = dispatch_once(
            store,
            lambda task: ExecutionOutcome(False, FailureKind.CONFIGURATION, message),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "blocked")
        self.assertNotIn("secret_token_value", store.snapshot.tasks[0].last_error)

    def test_arbitrary_executor_message_is_not_persisted(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        result = dispatch_once(
            store,
            lambda task: ExecutionOutcome(
                False, FailureKind.TRANSIENT, "token=do-not-store arbitrary provider payload",
            ),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "queued")
        self.assertNotIn("do-not-store", store.snapshot.tasks[0].last_error)

    def test_executor_exception_does_not_persist_exception_message(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        def broken(_):
            raise RuntimeError("token=do-not-store")
        result = dispatch_once(store, broken, owner="worker-a", now=NOW, clock=lambda: NOW)
        self.assertEqual(result.status, "blocked")
        self.assertNotIn("do-not-store", store.snapshot.tasks[0].last_error)


if __name__ == "__main__":
    unittest.main()


class SafeFailureDetailTests(unittest.TestCase):
    def test_fixed_reasons_survive(self):
        from openfooty_agents.coordinator.worker import _safe_failure_detail
        from openfooty_agents.providers.routing import FailureKind
        for message in (
            "Reviewed pull request is closed; a repair cannot be published",
            "Patch weakens test coverage (tautological_assertion)",
            "Patch weakens test coverage (assertions_reduced, test_skipped)",
        ):
            self.assertEqual(_safe_failure_detail(FailureKind.INVALID_OUTPUT, message), message)

    def test_arbitrary_text_is_not_persisted(self):
        from openfooty_agents.coordinator.worker import _safe_failure_detail
        from openfooty_agents.providers.routing import FailureKind
        for message in (
            "Patch weakens test coverage (made_up_code)",
            "Patch weakens test coverage (tautological_assertion) leaked model text",
            "Patch weakens test coverage ()",
            "Traceback: token=abc123",
        ):
            self.assertNotEqual(_safe_failure_detail(FailureKind.INVALID_OUTPUT, message), message)
