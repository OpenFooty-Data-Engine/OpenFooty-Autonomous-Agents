from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import unittest

from openfooty_agents.coordinator.completion import (
    CheckEvidence, CompletionEvidence, IndependentReview,
)
from openfooty_agents.coordinator.ledger import LedgerSnapshot, decode_snapshot, encode_snapshot
from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem, attach_reconnaissance
from openfooty_agents.coordinator.worker import ExecutionOutcome, dispatch_once
from openfooty_agents.recovery.repair_planner import RepairRequest
from openfooty_agents.providers.routing import FailureKind


NOW = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
SCAN = "a" * 64


class MemoryStore:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.blob_sha = "v1"
        self.saves = 0

    def load(self):
        return type("Version", (), {"snapshot": self.snapshot, "blob_sha": self.blob_sha})()

    def save(self, snapshot, expected_blob_sha):
        if expected_blob_sha != self.blob_sha:
            raise RuntimeError("CAS conflict")
        self.snapshot = decode_snapshot(encode_snapshot(snapshot))
        self.saves += 1
        self.blob_sha = f"v{self.saves + 1}"
        return self.load()


def queued_task(max_attempts=3, attempts=0):
    task = Task(
        task_id="task-1",
        repository="OpenFooty-Data-Engine/football-prediction-app",
        title="Small bounded task",
        priority=1,
        work_items=(WorkItem("item-1", "Inspect one module", ("module.py",), ("Tests pass",)),),
        acceptance_criteria=("Verified result",),
        max_attempts=max_attempts,
        attempts=attempts,
    )
    return attach_reconnaissance(task, SCAN)



def valid_completion():
    head = "b" * 40
    tree = "c" * 40
    checks = (
        CheckEvidence("unit-tests", head, "completed", "success"),
        CheckEvidence("handoff-action-smoke", head, "completed", "success"),
    )
    review = IndependentReview("auditor-1", "auditor", head, "approved")
    return CompletionEvidence(
        repository="OpenFooty-Data-Engine/football-prediction-app",
        pull_request=42, pr_state="open", is_draft=False, merged=False,
        author_id="engineering-1", pr_head_sha=head,
        tested_base_sha="a" * 40, tested_tree_sha=tree, published_tree_sha=tree,
        required_checks=("unit-tests", "handoff-action-smoke"),
        check_runs=checks, independent_review=review,
    )


class DispatchOnceTests(unittest.TestCase):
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


    def test_success_flag_without_completion_evidence_is_requeued(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        result = dispatch_once(
            store, lambda task: ExecutionOutcome(True),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "queued")
        self.assertEqual(store.snapshot.tasks[0].attempts, 1)
        self.assertNotEqual(store.snapshot.tasks[0].status, TaskStatus.COMPLETED)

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

    def test_exhausted_test_failure_enqueues_one_repair_task(self):
        store = MemoryStore(LedgerSnapshot((queued_task(max_attempts=1, attempts=1),)))
        request = RepairRequest(
            "invalid_output", "unit-tests", ("module.py",),
        )
        result = dispatch_once(
            store,
            lambda task: ExecutionOutcome(
                False, FailureKind.INVALID_OUTPUT, "test failure",
                repair_request=request,
            ),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "failed")
        repair_tasks = [task for task in store.snapshot.tasks if task.repair_of == "task-1"]
        self.assertEqual(len(repair_tasks), 1)
        self.assertEqual(repair_tasks[0].status, TaskStatus.QUEUED)
        self.assertEqual(repair_tasks[0].reconnaissance_sha, "")
        self.assertIn("unit-tests", repair_tasks[0].work_items[0].title)

    def test_malformed_repair_metadata_does_not_leave_claim_running(self):
        store = MemoryStore(LedgerSnapshot((queued_task(max_attempts=1, attempts=1),)))
        result = dispatch_once(
            store,
            lambda task: ExecutionOutcome(
                False, FailureKind.INVALID_OUTPUT, "test failure",
                repair_request="not-a-structured-request",
            ),
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "failed")
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.FAILED)
        self.assertFalse(store.snapshot.claims)
        self.assertEqual(len(store.snapshot.tasks), 1)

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

    def test_executor_exception_does_not_persist_exception_message(self):
        store = MemoryStore(LedgerSnapshot((queued_task(),)))
        def broken(_):
            raise RuntimeError("token=do-not-store")
        result = dispatch_once(store, broken, owner="worker-a", now=NOW, clock=lambda: NOW)
        self.assertEqual(result.status, "blocked")
        self.assertNotIn("do-not-store", store.snapshot.tasks[0].last_error)


if __name__ == "__main__":
    unittest.main()
