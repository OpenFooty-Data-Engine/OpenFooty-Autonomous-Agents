from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import unittest

from openfooty_agents.coordinator.completion import (
    CheckEvidence, CompletionEvidence, IndependentReview,
)
from openfooty_agents.coordinator.ledger import LedgerConflictError, LedgerSnapshot, decode_snapshot, encode_snapshot
from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
from openfooty_agents.coordinator.runtime import run_cycle, scan_next_ready_task_once
from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem, attach_reconnaissance
from openfooty_agents.coordinator.worker import ExecutionOutcome
from openfooty_agents.providers.routing import FailureKind


NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
SCAN = "a" * 64
SCAN_BASE = "b" * 40
REPOSITORY = "OpenFooty-Data-Engine/football-prediction-app"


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


def task(task_id, priority, status=TaskStatus.QUEUED, checkpoint=""):
    item = Task(
        task_id=task_id, repository=REPOSITORY, title=task_id,
        priority=priority,
        work_items=(WorkItem(f"{task_id}-item", "Inspect bounded scope", (f"{task_id}.py",), ("Tests pass",)),),
        acceptance_criteria=("Verified evidence",),
    )
    scanned = attach_reconnaissance(item, SCAN, SCAN_BASE)
    return replace(scanned, status=status, checkpoint=checkpoint)


def scan_report(repository=REPOSITORY, head_sha=SCAN_BASE, dirty="", truncated=False, read_only=True):
    report = {
        "schema_version": 1,
        "repository_root_name": "football-prediction-app",
        "repository": repository,
        "git": {"head_sha": head_sha, "working_tree_status": dirty},
        "inventory": [],
        "inventory_truncated": truncated,
        "scan_policy": {
            "read_only": read_only,
            "repository_code_executed": False,
            "secret_file_contents_read": False,
        },
    }
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    report["scan_id"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return report

def checkpoint():
    return encode_review_checkpoint(ReviewCheckpoint(
        repository=REPOSITORY, pull_request=42,
        tested_base_sha="b" * 40, tested_tree_sha="c" * 40,
        required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
    ))


def valid_evidence():
    head, tree = "d" * 40, "c" * 40
    return CompletionEvidence(
        repository=REPOSITORY, pull_request=42, pr_state="open",
        is_draft=False, merged=False, author_id="engineering",
        pr_head_sha=head, tested_base_sha="b" * 40,
        tested_tree_sha=tree, published_tree_sha=tree,
        required_checks=("unit-tests",),
        check_runs=(CheckEvidence("unit-tests", head, "completed", "success"),),
        independent_review=IndependentReview("trusted-auditor", "auditor", head, "approved"),
    )


class RuntimeCycleTests(unittest.TestCase):
    def test_reconciles_published_pr_before_dispatching_next_task(self):
        waiting = task("task-review", 1, TaskStatus.AWAITING_REVIEW, checkpoint())
        queued = task("task-next", 2)
        store = MemoryStore(LedgerSnapshot((waiting, queued)))
        called = []

        class Reader:
            def read(self, **kwargs):
                called.append("review")
                return valid_evidence()

        def scanner(selected):
            called.append("scan")
            return scan_report()

        def executor(selected):
            called.append("dispatch")
            self.assertEqual(selected.task_id, "task-next")
            self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.COMPLETED)
            return ExecutionOutcome(False, FailureKind.TRANSIENT, "temporary provider outage")

        result = run_cycle(
            store, executor, Reader(), scanner, owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.review.completed_task_ids, ("task-review",))
        self.assertEqual(result.dispatch.status, "queued")
        self.assertEqual(called, ["review", "scan", "dispatch"])

    def test_pending_review_does_not_block_other_ready_work(self):
        waiting = task("task-review", 1, TaskStatus.AWAITING_REVIEW, checkpoint())
        queued = task("task-next", 2)
        store = MemoryStore(LedgerSnapshot((waiting, queued)))
        called = []

        class Reader:
            def read(self, **kwargs):
                return replace(valid_evidence(),
                    independent_review=IndependentReview("", "", "", ""))

        result = run_cycle(
            store,
            lambda selected: (called.append(selected.task_id) or ExecutionOutcome(False, FailureKind.TRANSIENT)),
            Reader(), lambda selected: scan_report(), owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.review.pending_task_ids, ("task-review",))
        self.assertEqual(result.dispatch.status, "queued")
        self.assertEqual(called, ["task-next"])
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.AWAITING_REVIEW)

    def test_review_only_cycle_never_reexecutes_published_pr(self):
        waiting = task("task-review", 1, TaskStatus.AWAITING_REVIEW, checkpoint())
        store = MemoryStore(LedgerSnapshot((waiting,)))

        class Reader:
            def read(self, **kwargs):
                return valid_evidence()

        result = run_cycle(
            store, lambda _: self.fail("awaiting-review task must not be regenerated"),
            Reader(), lambda selected: self.fail("no queued task should be scanned"), owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.review.completed_task_ids, ("task-review",))
        self.assertEqual(result.dispatch.status, "idle")

    def test_review_reconciliation_retries_cas_without_losing_another_worker_update(self):
        waiting = task("task-review", 1, TaskStatus.AWAITING_REVIEW, checkpoint())
        concurrent = task("task-concurrent", 2)

        class ConflictOnceStore(MemoryStore):
            def __init__(self):
                super().__init__(LedgerSnapshot((waiting,)))
                self.conflicted = False
            def save(self, snapshot, expected_blob_sha):
                if not self.conflicted:
                    self.conflicted = True
                    self.snapshot = LedgerSnapshot((waiting, concurrent))
                    self.blob_sha = "external-v2"
                    raise LedgerConflictError("CAS conflict")
                return super().save(snapshot, expected_blob_sha)

        store = ConflictOnceStore()
        class Reader:
            def read(self, **kwargs):
                return valid_evidence()

        from openfooty_agents.coordinator.review import reconcile_review_once
        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.completed_task_ids, ("task-review",))
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.COMPLETED)
        self.assertEqual(store.snapshot.tasks[1].task_id, "task-concurrent")
        self.assertEqual(store.snapshot.tasks[1].status, TaskStatus.QUEUED)

    def test_scan_attachment_retries_cas_and_keeps_concurrent_task(self):
        unscanned = replace(task("task-new", 1), reconnaissance_sha="", reconnaissance_base_sha="")
        concurrent = task("task-concurrent", 2)
        class ConflictOnceStore(MemoryStore):
            def __init__(self):
                super().__init__(LedgerSnapshot((unscanned,)))
                self.conflicted = False
            def save(self, snapshot, expected_blob_sha):
                if not self.conflicted:
                    self.conflicted = True
                    self.snapshot = LedgerSnapshot((unscanned, concurrent))
                    self.blob_sha = "external-v2"
                    raise LedgerConflictError("CAS conflict")
                return super().save(snapshot, expected_blob_sha)

        store = ConflictOnceStore()
        result = scan_next_ready_task_once(store, lambda selected: scan_report(head_sha="e" * 40))
        self.assertTrue(result.updated)
        self.assertEqual(len(store.snapshot.tasks), 2)
        self.assertEqual(store.snapshot.tasks[0].reconnaissance_base_sha, "e" * 40)
        self.assertEqual(store.snapshot.tasks[1].task_id, "task-concurrent")



    def test_scanner_without_evidence_leaves_the_cycle_without_dispatch(self):
        unscanned = replace(task("task-new", 1), reconnaissance_sha="", reconnaissance_base_sha="")
        store = MemoryStore(LedgerSnapshot((unscanned,)))
        result = scan_next_ready_task_once(store, lambda selected: None)
        self.assertFalse(result.updated)
        self.assertIsNone(result.task_id)
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.QUEUED)

    def test_unscanned_task_is_scanned_and_persisted_before_claim(self):
        unscanned = replace(task("task-new", 1), reconnaissance_sha="", reconnaissance_base_sha="")
        store = MemoryStore(LedgerSnapshot((unscanned,)))
        seen = []

        class Reader:
            def read(self, **kwargs):
                return valid_evidence()

        def scanner(selected):
            seen.append("scan")
            return scan_report(head_sha="e" * 40)

        def executor(selected):
            seen.append("dispatch")
            self.assertEqual(selected.reconnaissance_sha, "f" * 64)
            self.assertEqual(selected.reconnaissance_base_sha, "e" * 40)
            return ExecutionOutcome(False, FailureKind.TRANSIENT)

        result = run_cycle(
            store, executor, Reader(), scanner,
            owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertTrue(result.reconnaissance.updated)
        self.assertEqual(result.reconnaissance.base_sha, "e" * 40)
        self.assertEqual(seen, ["scan", "dispatch"])

    def test_wrong_repository_or_unsafe_scan_report_blocks_dispatch(self):
        queued = task("task-new", 1)
        store = MemoryStore(LedgerSnapshot((queued,)))

        class Reader:
            def read(self, **kwargs):
                return valid_evidence()

        tampered_digest = {**scan_report(), "repository": "OpenFooty-Data-Engine/other-repo"}
        for bad_report in (
            scan_report(repository="OpenFooty-Data-Engine/other-repo"),
            tampered_digest,
            scan_report(truncated=True),
            scan_report(read_only=False),
            scan_report(dirty=" M src/a.py"),
        ):
            with self.subTest(report=bad_report), self.assertRaises(ValueError):
                run_cycle(
                    store, lambda _: self.fail("unsafe scan must not dispatch"),
                    Reader(), lambda selected: bad_report,
                    owner="worker-a", now=NOW, clock=lambda: NOW,
                )


    def test_execution_scope_scans_and_dispatches_only_allowed_repository(self):
        sandbox = "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"
        outside = task("outside-sandbox", 1)
        inside = replace(task("sandbox-task", 2), repository=sandbox)
        store = MemoryStore(LedgerSnapshot((outside, inside)))
        scanned = []
        dispatched = []

        class Reader:
            def read(self, **kwargs):
                raise AssertionError("No review checkpoint should need reconciliation")

        def scanner(selected):
            scanned.append(selected.task_id)
            return scan_report(repository=selected.repository)

        def executor(selected):
            dispatched.append(selected.task_id)
            return ExecutionOutcome(False, FailureKind.TRANSIENT)

        result = run_cycle(
            store, executor, Reader(), scanner,
            owner="sandbox-worker", now=NOW, clock=lambda: NOW,
            execution_repositories=(sandbox,),
        )
        self.assertEqual(scanned, ["sandbox-task"])
        self.assertEqual(dispatched, ["sandbox-task"])
        self.assertEqual(result.dispatch.status, "queued")
        self.assertEqual(
            next(item for item in store.snapshot.tasks if item.task_id == "outside-sandbox").status,
            TaskStatus.QUEUED,
        )


    def test_repair_only_cycle_never_dispatches_ordinary_queued_work(self):
        ordinary = task("ordinary-task", 1)
        repair = replace(task("review-repair", 2), repair_of="root-task")
        store = MemoryStore(LedgerSnapshot((ordinary, repair)))
        dispatched = []

        class Reader:
            def read(self, **kwargs):
                raise AssertionError("No awaiting-review task should need evidence")

        result = run_cycle(
            store,
            lambda selected: (
                dispatched.append(selected.task_id)
                or ExecutionOutcome(False, FailureKind.TRANSIENT, "retryable test outcome")
            ),
            Reader(),
            lambda selected: scan_report(),
            owner="repair-worker", now=NOW, clock=lambda: NOW,
            repair_only=True,
        )
        self.assertEqual(dispatched, ["review-repair"])
        self.assertEqual(result.dispatch.status, "queued")
        self.assertEqual(
            next(item for item in store.snapshot.tasks if item.task_id == "ordinary-task").status,
            TaskStatus.QUEUED,
        )


    def test_repair_only_cycle_scopes_review_reconciliation_to_authorized_repositories(self):
        control_plane = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        allowed_checkpoint = checkpoint()
        other_checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=control_plane, pull_request=43,
            tested_base_sha="e" * 40, tested_tree_sha="f" * 40,
            required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
        ))
        allowed = task("allowed-review", 1, TaskStatus.AWAITING_REVIEW, allowed_checkpoint)
        unrelated = replace(
            task("unrelated-review", 2, TaskStatus.AWAITING_REVIEW, other_checkpoint),
            repository=control_plane,
        )
        store = MemoryStore(LedgerSnapshot((allowed, unrelated)))
        evidence_calls = []

        class Reader:
            def read(self, **kwargs):
                evidence_calls.append(kwargs["repository"])
                return replace(valid_evidence(), repository=kwargs["repository"])

        result = run_cycle(
            store, lambda _: self.fail("repair-only review must not dispatch ordinary work"),
            Reader(), lambda _: self.fail("no queued repair should be scanned"),
            owner="repair-worker", now=NOW, clock=lambda: NOW,
            repair_only=True, review_repositories=(REPOSITORY,),
        )
        self.assertEqual(evidence_calls, [REPOSITORY])
        self.assertEqual(result.review.completed_task_ids, ("allowed-review",))
        self.assertEqual(
            next(item for item in store.snapshot.tasks if item.task_id == "unrelated-review").status,
            TaskStatus.AWAITING_REVIEW,
        )


if __name__ == "__main__":
    unittest.main()


class BoundedMultiTaskCycleTests(unittest.TestCase):
    """A higher bound repeats scan-then-dispatch; it never runs two tasks at once."""

    def _store(self, *tasks):
        return MemoryStore(LedgerSnapshot(tuple(tasks)))

    def _reader(self):
        class Reader:
            def read(self, **kwargs):
                return replace(valid_evidence(),
                    independent_review=IndependentReview("", "", "", ""))
        return Reader()

    @staticmethod
    def _published(_selected):
        # A successful execution publishes a PR and waits for review, which is
        # what takes the task out of the queued pool for the next round.
        return ExecutionOutcome(False, awaiting_review=True, checkpoint=checkpoint())

    def test_default_bound_dispatches_one_task(self):
        store = self._store(task("task-a", 1), task("task-b", 2))
        ran = []
        result = run_cycle(
            store, lambda selected: (ran.append(selected.task_id) or self._published(selected)),
            self._reader(), lambda selected: scan_report(), owner="worker-a", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(ran, ["task-a"])
        self.assertEqual(len(result.rounds), 1)

    def test_higher_bound_dispatches_each_task_in_priority_order(self):
        store = self._store(task("task-a", 1), task("task-b", 2))
        ran = []
        result = run_cycle(
            store, lambda selected: (ran.append(selected.task_id) or self._published(selected)),
            self._reader(), lambda selected: scan_report(), owner="worker-a", now=NOW, clock=lambda: NOW,
            max_tasks_per_cycle=2,
        )
        self.assertEqual(ran, ["task-a", "task-b"])
        self.assertEqual(len(result.rounds), 2)
        self.assertEqual(result.dispatch.task_id, "task-a", "the legacy field mirrors the first round")

    def test_tasks_sharing_a_path_are_serialised_not_run_together(self):
        shared = "shared.py"
        first = replace(task("task-a", 1), work_items=(WorkItem("a", "Inspect", (shared,), ("ok",)),))
        second = replace(task("task-b", 2), work_items=(WorkItem("b", "Inspect", (shared,), ("ok",)),))
        store = self._store(first, second)
        observed = []

        def executor(selected):
            statuses = {item.task_id: item.status for item in store.snapshot.tasks}
            observed.append((selected.task_id, statuses.get("task-a")))
            return self._published(selected)

        run_cycle(
            store, executor, self._reader(), lambda selected: scan_report(),
            owner="worker-a", now=NOW, clock=lambda: NOW, max_tasks_per_cycle=2,
        )
        self.assertEqual([item[0] for item in observed], ["task-a", "task-b"])
        self.assertNotEqual(
            observed[1][1], TaskStatus.RUNNING,
            "the second task must start only after the first settled",
        )

    def test_an_idle_round_stops_the_cycle(self):
        store = self._store(task("task-a", 1))
        ran = []
        result = run_cycle(
            store, lambda selected: (ran.append(selected.task_id) or self._published(selected)),
            self._reader(), lambda selected: scan_report(), owner="worker-a", now=NOW, clock=lambda: NOW,
            max_tasks_per_cycle=3,
        )
        self.assertEqual(ran, ["task-a"])
        self.assertEqual(len(result.rounds), 2, "one dispatch round plus one idle round")

    def test_bounds_outside_the_allowlist_are_rejected(self):
        store = self._store()
        for bound in (0, 4, True, "2"):
            with self.assertRaises(ValueError):
                run_cycle(
                    store, lambda selected: ExecutionOutcome(True), self._reader(),
                    lambda selected: scan_report(), owner="worker-a", now=NOW,
                    clock=lambda: NOW, max_tasks_per_cycle=bound,
                )
