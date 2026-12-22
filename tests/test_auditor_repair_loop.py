from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import unittest

from openfooty_agents.coordinator.completion import (
    CheckEvidence, CompletionEvidence, IndependentReview, ReviewFinding,
    StaleReviewCheckpointError,
)
from openfooty_agents.coordinator.ledger import LedgerSnapshot, decode_snapshot, encode_snapshot
from openfooty_agents.coordinator.production_cycle import _append_external_review_candidate
from openfooty_agents.coordinator.review import (
    REVIEW_ONLY_REPAIR_BLOCK_REASON,
    ReviewCheckpoint, decode_review_checkpoint, encode_review_checkpoint, reconcile_review_once,
)
from openfooty_agents.coordinator.runtime import run_cycle
from openfooty_agents.coordinator.worker import ExecutionOutcome
from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem, apply_failure


REPOSITORY = "OpenFooty-Data-Engine/football-prediction-app"
HEAD = "d" * 40
BASE = "b" * 40
TREE = "c" * 40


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


def waiting_task():
    checkpoint = encode_review_checkpoint(ReviewCheckpoint(
        repository=REPOSITORY, pull_request=42,
        tested_base_sha=BASE, tested_tree_sha=TREE,
        required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
    ))
    return Task(
        task_id="task-original", repository=REPOSITORY, title="Original work",
        priority=1,
        work_items=(WorkItem("original-item", "Implement feature", ("src/feature.py",),
                             ("Original acceptance criterion",)),),
        acceptance_criteria=("Original acceptance criterion",),
        status=TaskStatus.AWAITING_REVIEW, checkpoint=checkpoint,
    )


def rejection(**overrides):
    values = dict(
        repository=REPOSITORY, pull_request=42, pr_state="open",
        is_draft=False, merged=False, author_id="engineering-agent",
        pr_head_sha=HEAD, pr_head_branch="agent/feature-branch",
        pr_head_repository=REPOSITORY,
        tested_base_sha=BASE, tested_tree_sha=TREE,
        published_tree_sha=TREE, required_checks=("unit-tests",),
        check_runs=(CheckEvidence("unit-tests", HEAD, "completed", "success"),),
        independent_review=IndependentReview("", "", "", ""),
        review_decision="changes_requested",
        review_reviewer_id="trusted-auditor",
        review_reviewed_sha=HEAD,
        review_findings=(ReviewFinding(
            finding_id="98765", reviewer_id="trusted-auditor",
            reviewed_sha=HEAD, path="src/feature.py",
            body="Handle the missing-value case before returning.",
        ),),
    )
    values.update(overrides)
    return CompletionEvidence(**values)


class AuditorRepairLoopTests(unittest.TestCase):
    def test_trusted_exact_head_rejection_creates_durable_engineering_repair(self):
        original = replace(
            waiting_task(),
            attempts=1,
            attempt_history=("attempt=1;failure=transient",),
        )
        store = MemoryStore(LedgerSnapshot((original,)))

        class Reader:
            def read(self, **kwargs):
                return rejection()

        result = reconcile_review_once(store, Reader())
        self.assertEqual(len(result.repair_task_ids), 1)
        repair = next(item for item in store.snapshot.tasks if item.task_id == result.repair_task_ids[0])
        self.assertEqual(repair.repair_of, original.task_id)
        self.assertEqual(repair.role, "engineering2")
        self.assertEqual(repair.status, TaskStatus.QUEUED)
        self.assertEqual(repair.work_items[0].paths, ("src/feature.py",))
        self.assertEqual(repair.repair_pull_request, 42)
        self.assertEqual(repair.repair_branch, "agent/feature-branch")
        self.assertEqual(repair.repair_head_sha, HEAD)
        self.assertEqual(repair.repair_pr_base_sha, BASE)
        self.assertTrue(any("98765" in item for item in repair.acceptance_criteria))
        self.assertIn(original, store.snapshot.tasks)
        preserved = next(item for item in store.snapshot.tasks if item.task_id == original.task_id)
        self.assertEqual(preserved.attempt_history, original.attempt_history)
        self.assertEqual(preserved.attempts, 1)

    def test_duplicate_parent_records_share_one_repair_for_the_same_head(self):
        engineering = waiting_task()
        review_record = replace(
            engineering, task_id="external-pr-review-42", role="evidence_review",
            title="Independent review and guarded merge for PR #42",
        )
        store = MemoryStore(LedgerSnapshot((engineering, review_record)))

        class Reader:
            def read(self, **kwargs):
                return rejection()

        result = reconcile_review_once(store, Reader())
        self.assertEqual(len(result.repair_task_ids), 1)
        repairs = [item for item in store.snapshot.tasks if item.role == "engineering2"]
        self.assertEqual(len(repairs), 1)
        self.assertEqual(repairs[0].repair_pull_request, 42)
        self.assertEqual(repairs[0].repair_head_sha, HEAD)

    def test_attempt_history_is_recorded_and_round_trips_the_ledger(self):
        failed = apply_failure(waiting_task(), "transient", "safe retry detail")
        self.assertEqual(failed.attempt_history, ("attempt=1;failure=transient",))
        restored = decode_snapshot(encode_snapshot(LedgerSnapshot((failed,))))
        self.assertEqual(restored.tasks[0].attempt_history, failed.attempt_history)

    def test_repeated_reconciliation_is_idempotent(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))

        class Reader:
            def read(self, **kwargs):
                return rejection()

        first = reconcile_review_once(store, Reader())
        second = reconcile_review_once(store, Reader())
        self.assertEqual(first.repair_task_ids, second.repair_task_ids)
        self.assertEqual(sum(item.repair_of == "task-original" for item in store.snapshot.tasks), 1)

    def test_untrusted_reviewer_cannot_trigger_repair(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))

        class Reader:
            def read(self, **kwargs):
                return rejection(review_reviewer_id="unknown-reviewer")

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.pending_task_ids, ("task-original",))
        self.assertFalse(result.repair_task_ids)
        self.assertEqual(len(store.snapshot.tasks), 1)

    def test_cross_fork_reviewed_pr_cannot_be_repaired_in_place(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))

        class Reader:
            def read(self, **kwargs):
                return rejection(pr_head_repository="someone-else/football-prediction-app")

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.blocked_task_ids, ("task-original",))
        self.assertFalse(result.repair_task_ids)
        self.assertEqual(len(store.snapshot.tasks), 1)

    def test_stale_review_sha_cannot_trigger_repair(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))

        class Reader:
            def read(self, **kwargs):
                return rejection(review_reviewed_sha="e" * 40)

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.pending_task_ids, ("task-original",))
        self.assertFalse(result.repair_task_ids)

    def test_only_actionable_inline_findings_create_repair(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))

        class Reader:
            def read(self, **kwargs):
                return rejection(review_findings=())

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.blocked_task_ids, ("task-original",))
        self.assertFalse(result.repair_task_ids)

    def test_invalid_path_in_finding_fails_closed(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))

        class Reader:
            def read(self, **kwargs):
                return rejection(review_findings=(ReviewFinding(
                    finding_id="1", reviewer_id="trusted-auditor",
                    reviewed_sha=HEAD, path="../secrets.txt", body="Expose secret",
                ),))

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.blocked_task_ids, ("task-original",))
        self.assertFalse(result.repair_task_ids)

    def test_finding_path_count_is_bounded(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))
        findings = tuple(ReviewFinding(
            finding_id=str(index), reviewer_id="trusted-auditor",
            reviewed_sha=HEAD, path=f"src/file{index}.py", body="Feedback",
        ) for index in range(16))

        class Reader:
            def read(self, **kwargs):
                return rejection(review_findings=findings)

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.blocked_task_ids, ("task-original",))
        self.assertFalse(result.repair_task_ids)

    def test_pending_review_does_not_trigger_repair(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))

        class Reader:
            def read(self, **kwargs):
                return replace(rejection(), review_decision="")

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.pending_task_ids, ("task-original",))
        self.assertFalse(result.repair_task_ids)

    def test_stale_commit_parent_blocks_checkpoint_for_operator_reconciliation(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))

        class Reader:
            def read(self, **kwargs):
                raise StaleReviewCheckpointError(
                    "PR commit parent does not match the tested base commit"
                )

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.blocked_task_ids, ("task-original",))
        self.assertFalse(result.pending_task_ids)
        self.assertFalse(result.repair_task_ids)
        blocked = store.snapshot.tasks[0]
        self.assertEqual(blocked.status, TaskStatus.BLOCKED)
        self.assertIn("tested review checkpoint", blocked.last_error)
        self.assertIn("operator reconciliation required", blocked.last_error)

    def test_stale_published_tree_blocks_checkpoint_for_operator_reconciliation(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))

        class Reader:
            def read(self, **kwargs):
                return rejection(published_tree_sha="e" * 40)

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.blocked_task_ids, ("task-original",))
        self.assertFalse(result.pending_task_ids)
        self.assertFalse(result.repair_task_ids)
        blocked = store.snapshot.tasks[0]
        self.assertEqual(blocked.status, TaskStatus.BLOCKED)
        self.assertIn("Published PR tree", blocked.last_error)
        self.assertIn("operator reconciliation required", blocked.last_error)

    def test_merged_pr_with_a_repair_advanced_head_completes_the_lineage(self):
        original = waiting_task()
        store = MemoryStore(LedgerSnapshot((original,)))
        repaired_tree = "d" * 40
        approved_head = "b" * 40

        class Reader:
            def read(self, **kwargs):
                return rejection(
                    pr_state="closed", merged=True,
                    pr_head_sha=approved_head,
                    published_tree_sha=repaired_tree,
                    check_runs=(CheckEvidence("unit-tests", approved_head, "completed", "success"),),
                    independent_review=IndependentReview(
                        "trusted-auditor", "auditor", approved_head, "approved",
                    ),
                    review_decision="approved",
                    review_reviewed_sha=approved_head,
                    review_findings=(),
                )

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.completed_task_ids, ("task-original",))
        self.assertFalse(result.blocked_task_ids)
        self.assertFalse(result.pending_task_ids)
        done = store.snapshot.tasks[0]
        self.assertEqual(done.status, TaskStatus.COMPLETED)
        from openfooty_agents.coordinator.review import decode_review_checkpoint
        checkpoint = decode_review_checkpoint(done.checkpoint)
        self.assertEqual(checkpoint.tested_tree_sha, repaired_tree)

    def test_merged_pr_with_an_untrusted_advanced_head_is_still_blocked(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))

        class Reader:
            def read(self, **kwargs):
                return rejection(
                    pr_state="closed", merged=True,
                    published_tree_sha="d" * 40,
                    review_decision="", review_reviewer_id="",
                    review_reviewed_sha="", review_findings=(),
                )

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.blocked_task_ids, ("task-original",))
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.BLOCKED)

    def test_repair_is_moot_once_its_lineage_completed(self):
        from openfooty_agents.coordinator.review import repair_is_moot

        parent = replace(waiting_task(), status=TaskStatus.COMPLETED)
        repair = replace(
            waiting_task(), task_id="repair-child", role="engineering2",
            status=TaskStatus.QUEUED, repair_of=parent.task_id,
        )
        self.assertTrue(repair_is_moot(repair, {parent.task_id: parent, repair.task_id: repair}))
        pending_parent = replace(parent, status=TaskStatus.AWAITING_REVIEW)
        self.assertFalse(repair_is_moot(
            repair, {pending_parent.task_id: pending_parent, repair.task_id: repair},
        ))

    def test_merged_pr_without_exact_head_auditor_evidence_is_blocked(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))

        class Reader:
            def read(self, **kwargs):
                return rejection(
                    pr_state="closed", merged=True,
                    review_decision="", review_reviewer_id="",
                    review_reviewed_sha="", review_findings=(),
                )

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.blocked_task_ids, ("task-original",))
        self.assertFalse(result.pending_task_ids)
        self.assertFalse(result.repair_task_ids)
        blocked = store.snapshot.tasks[0]
        self.assertEqual(blocked.status, TaskStatus.BLOCKED)
        self.assertIn("operator reconciliation required", blocked.last_error)

    def test_end_to_end_rejection_reconnaissance_repair_and_fresh_approval(self):
        original = waiting_task()
        store = MemoryStore(LedgerSnapshot((original,)))
        now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        new_tree = "f" * 40
        new_head = "a" * 40
        repair_checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=REPOSITORY, pull_request=42,
            tested_base_sha=BASE, tested_tree_sha=new_tree,
            required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
        ))
        calls = []

        def scan_report(selected):
            report = {
                "schema_version": 1,
                "repository_root_name": "football-prediction-app",
                "repository": selected.repository,
                "git": {"head_sha": HEAD, "working_tree_status": ""},
                "inventory": [],
                "inventory_truncated": False,
                "scan_policy": {
                    "read_only": True,
                    "repository_code_executed": False,
                    "secret_file_contents_read": False,
                },
            }
            canonical = json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            report["scan_id"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            return report

        class Reader:
            def read(self, **kwargs):
                if kwargs["tested_tree_sha"] == TREE:
                    return rejection()
                return CompletionEvidence(
                    repository=REPOSITORY, pull_request=42, pr_state="open",
                    is_draft=False, merged=False, author_id="engineering-agent",
                    pr_head_sha=new_head, tested_base_sha=BASE,
                    tested_tree_sha=new_tree, published_tree_sha=new_tree,
                    required_checks=("unit-tests",),
                    check_runs=(CheckEvidence("unit-tests", new_head, "completed", "success"),),
                    independent_review=IndependentReview(
                        "trusted-auditor", "auditor", new_head, "approved",
                    ),
                    review_decision="approved",
                    review_reviewer_id="trusted-auditor",
                    review_reviewed_sha=new_head,
                )

        def executor(selected):
            calls.append(selected)
            self.assertEqual(selected.reconnaissance_base_sha, HEAD)
            return ExecutionOutcome(
                False, message="Reviewable PR published",
                awaiting_review=True, checkpoint=repair_checkpoint,
            )

        first = run_cycle(
            store, executor, Reader(), scan_report,
            owner="worker-repair", now=now, clock=lambda: now,
            repair_only=True,
        )
        self.assertEqual(first.review.repair_task_ids, (calls[0].task_id,))
        self.assertEqual(first.dispatch.status, "awaiting_review")
        self.assertEqual(calls[0].role, "engineering2")
        self.assertTrue(calls[0].reconnaissance_sha)

        second = run_cycle(
            store, lambda _: self.fail("approved repair must not be executed again"),
            Reader(), lambda _: self.fail("no queued work remains"),
            owner="worker-review", now=now, clock=lambda: now,
        )
        self.assertEqual(
            set(second.review.completed_task_ids),
            {calls[0].task_id, original.task_id},
        )
        repaired = next(item for item in store.snapshot.tasks if item.task_id == calls[0].task_id)
        self.assertEqual(repaired.status, TaskStatus.COMPLETED)
        self.assertEqual(repaired.repair_of, original.task_id)
        original_after_repair = next(item for item in store.snapshot.tasks if item.task_id == original.task_id)
        self.assertEqual(original_after_repair.status, TaskStatus.COMPLETED)

    def test_evidence_repository_must_match_task_and_checkpoint_repository(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))

        class Reader:
            def read(self, **kwargs):
                return rejection(repository="someone-else/football-prediction-app")

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.pending_task_ids, ("task-original",))
        self.assertFalse(result.repair_task_ids)
        self.assertEqual(len(store.snapshot.tasks), 1)

    def test_ancestor_is_not_completed_when_its_pr_base_checkpoint_differs(self):
        original = waiting_task()
        other_base = "e" * 40
        repaired_tree = "f" * 40
        repaired_head = "a" * 40
        child_checkpoint = encode_review_checkpoint(ReviewCheckpoint(
            repository=REPOSITORY, pull_request=42,
            tested_base_sha=other_base, tested_tree_sha=repaired_tree,
            required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
        ))
        child = Task(
            task_id="repair-child",
            repository=REPOSITORY,
            title="Repair reviewed PR",
            priority=1,
            work_items=(WorkItem(
                "finding-1", "Fix reviewer finding",
                ("src/feature.py",), ("Fix the finding",),
            ),),
            acceptance_criteria=("Fix the finding",),
            repair_of=original.task_id,
            role="engineering2",
            status=TaskStatus.AWAITING_REVIEW,
            checkpoint=child_checkpoint,
            repair_pull_request=42,
            repair_branch="agent/feature-branch",
            repair_head_sha=HEAD,
            repair_pr_base_sha=other_base,
        )
        store = MemoryStore(LedgerSnapshot((original, child)))

        class Reader:
            def read(self, **kwargs):
                return CompletionEvidence(
                    repository=REPOSITORY, pull_request=42, pr_state="open",
                    is_draft=False, merged=False, author_id="engineering-agent",
                    pr_head_sha=repaired_head, tested_base_sha=other_base,
                    tested_tree_sha=repaired_tree, published_tree_sha=repaired_tree,
                    required_checks=("unit-tests",),
                    check_runs=(CheckEvidence("unit-tests", repaired_head, "completed", "success"),),
                    independent_review=IndependentReview(
                        "trusted-auditor", "auditor", repaired_head, "approved",
                    ),
                    review_decision="approved",
                    review_reviewer_id="trusted-auditor",
                    review_reviewed_sha=repaired_head,
                    pr_head_branch="agent/feature-branch",
                    pr_head_repository=REPOSITORY,
                )

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.completed_task_ids, ("repair-child",))
        self.assertIn(original.task_id, result.pending_task_ids)
        original_after = next(item for item in store.snapshot.tasks if item.task_id == original.task_id)
        self.assertEqual(original_after.status, TaskStatus.AWAITING_REVIEW)

    def test_repair_attempt_limit_blocks_without_overwriting_history(self):
        original = waiting_task()
        old_repairs = tuple(Task(
            task_id=f"old-repair-{index}", repository=REPOSITORY,
            title="Prior repair", priority=1,
            work_items=(WorkItem(f"old-item-{index}", "Prior repair",
                                 ("src/feature.py",), ("Prior feedback",)),),
            acceptance_criteria=("Prior feedback",), repair_of=original.task_id,
            status=TaskStatus.FAILED,
        ) for index in range(3))
        store = MemoryStore(LedgerSnapshot((original,) + old_repairs))

        class Reader:
            def read(self, **kwargs):
                return rejection()

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.blocked_task_ids, ("task-original",))
        self.assertEqual(len(store.snapshot.tasks), 4)
        self.assertTrue(all(item in store.snapshot.tasks for item in old_repairs))
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.BLOCKED)


if __name__ == "__main__":
    unittest.main()


class BlockedReviewSettlementTests(unittest.TestCase):
    """A blocked review record must not stay blocked after its PR merged."""

    BLOCKED_REASON = "No repair access profile exists for the target repository"

    def _blocked_review(self):
        return replace(
            waiting_task(), task_id="external-pr-review-42", role="evidence_review",
            status=TaskStatus.BLOCKED, last_error=self.BLOCKED_REASON,
        )

    def _merged(self, **overrides):
        merged_head = overrides.pop("merged_head", HEAD)
        reviewed_sha = overrides.pop("reviewed_sha", merged_head)
        values = dict(
            pr_state="closed", merged=True, published_tree_sha="e" * 40,
            pr_head_sha=merged_head,
            check_runs=(CheckEvidence("unit-tests", merged_head, "completed", "success"),),
            independent_review=IndependentReview(
                "trusted-auditor", "auditor", reviewed_sha, "approved",
            ),
            review_decision="approved", review_reviewed_sha=reviewed_sha,
            review_findings=(),
        )
        values.update(overrides)
        return rejection(**values)

    @staticmethod
    def _reader(evidence):
        class Reader:
            def read(self, **kwargs):
                return evidence
        return Reader()

    def test_blocked_review_record_completes_when_the_merged_head_is_trusted(self):
        blocked = self._blocked_review()
        store = MemoryStore(LedgerSnapshot((blocked,)))

        result = reconcile_review_once(store, self._reader(self._merged()))

        self.assertEqual(result.completed_task_ids, (blocked.task_id,))
        settled = store.snapshot.tasks[0]
        self.assertEqual(settled.status, TaskStatus.COMPLETED)
        self.assertEqual(settled.last_error, "")

    def test_blocked_review_record_stays_blocked_without_exact_head_approval(self):
        blocked = self._blocked_review()
        store = MemoryStore(LedgerSnapshot((blocked,)))

        # The approval covers an earlier head; the merged commit is unreviewed.
        result = reconcile_review_once(
            store,
            self._reader(self._merged(merged_head="a" * 40, reviewed_sha=HEAD)),
        )

        self.assertEqual(result.completed_task_ids, ())
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.BLOCKED)
        self.assertEqual(store.snapshot.tasks[0].last_error, self.BLOCKED_REASON)

    def test_blocked_record_for_an_open_pr_stays_blocked(self):
        blocked = self._blocked_review()
        store = MemoryStore(LedgerSnapshot((blocked,)))

        reconcile_review_once(
            store, self._reader(self._merged(pr_state="open", merged=False)),
        )

        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.BLOCKED)

    def test_blocked_engineering_record_is_not_settled_by_a_merge(self):
        blocked = replace(
            waiting_task(), status=TaskStatus.BLOCKED, last_error=self.BLOCKED_REASON,
        )
        store = MemoryStore(LedgerSnapshot((blocked,)))

        result = reconcile_review_once(store, self._reader(self._merged()))

        self.assertEqual(result.completed_task_ids, ())
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.BLOCKED)


class StaleCheckpointSettlementTests(unittest.TestCase):
    """A checkpoint that cannot be proven must not stay blocked forever."""

    def store(self):
        return MemoryStore(LedgerSnapshot((waiting_task(),)))

    def reconcile(self, store, state):
        from openfooty_agents.coordinator.completion import StaleReviewCheckpointError

        class Reader:
            def read(self, **kwargs):
                raise StaleReviewCheckpointError("PR head is not ahead of the exact tested base commit")

            def merge_state(self, **kwargs):
                if state is None:
                    raise RuntimeError("github unavailable")
                return state

        return reconcile_review_once(store, Reader())

    def record(self, store):
        return next(item for item in store.snapshot.tasks if item.task_id == "task-original")

    def test_merged_pull_request_ends_the_record_instead_of_blocking_it(self):
        store = self.store()
        result = self.reconcile(store, "merged")
        record = self.record(store)
        self.assertEqual(record.status, TaskStatus.FAILED)
        self.assertEqual(
            record.last_error,
            "Merged pull request does not descend from the tested base; completion could not be verified",
        )
        self.assertEqual(result.failed_task_ids, ("task-original",))
        self.assertEqual(result.blocked_task_ids, ())

    def test_open_pull_request_stays_blocked_because_a_human_can_still_act(self):
        store = self.store()
        result = self.reconcile(store, "open")
        self.assertEqual(self.record(store).status, TaskStatus.BLOCKED)
        self.assertEqual(result.blocked_task_ids, ("task-original",))
        self.assertEqual(result.failed_task_ids, ())

    def test_closed_unmerged_pull_request_stays_blocked(self):
        store = self.store()
        self.reconcile(store, "closed")
        self.assertEqual(self.record(store).status, TaskStatus.BLOCKED)

    def test_unreadable_state_never_settles_the_record(self):
        store = self.store()
        self.reconcile(store, None)
        self.assertEqual(self.record(store).status, TaskStatus.BLOCKED)


class CheapEvidenceProbeTests(unittest.TestCase):
    """A record that cannot settle this cycle must not cost a full read."""

    def test_incomplete_checks_skip_the_full_read(self):
        checkpoint = ReviewCheckpoint(
            repository=REPOSITORY, pull_request=42,
            tested_base_sha=BASE, tested_tree_sha=TREE,
            required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
            observed_head_sha=HEAD,
        )
        task = replace(waiting_task(), checkpoint=encode_review_checkpoint(checkpoint))
        store = MemoryStore(LedgerSnapshot((task,)))
        reads = []

        class Reader:
            def read(self, **kwargs):
                reads.append(kwargs)
                return rejection()

            def checks_incomplete(self, **kwargs):
                return True

        result = reconcile_review_once(store, Reader())
        self.assertEqual(reads, [], "an unsettled head must not trigger a full read")
        self.assertEqual(result.pending_task_ids, ("task-original",))

    def test_completed_checks_still_read_the_full_evidence(self):
        checkpoint = ReviewCheckpoint(
            repository=REPOSITORY, pull_request=42,
            tested_base_sha=BASE, tested_tree_sha=TREE,
            required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
            observed_head_sha=HEAD,
        )
        task = replace(waiting_task(), checkpoint=encode_review_checkpoint(checkpoint))
        store = MemoryStore(LedgerSnapshot((task,)))
        reads = []

        class Reader:
            def read(self, **kwargs):
                reads.append(kwargs)
                return rejection()

            def checks_incomplete(self, **kwargs):
                return False

        reconcile_review_once(store, Reader())
        self.assertEqual(len(reads), 1)

    def test_a_failed_probe_falls_back_to_the_full_read(self):
        checkpoint = ReviewCheckpoint(
            repository=REPOSITORY, pull_request=42,
            tested_base_sha=BASE, tested_tree_sha=TREE,
            required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
            observed_head_sha=HEAD,
        )
        task = replace(waiting_task(), checkpoint=encode_review_checkpoint(checkpoint))
        store = MemoryStore(LedgerSnapshot((task,)))
        reads = []

        class Reader:
            def read(self, **kwargs):
                reads.append(kwargs)
                return rejection()

            def checks_incomplete(self, **kwargs):
                raise RuntimeError("github unavailable")

        reconcile_review_once(store, Reader())
        self.assertEqual(len(reads), 1)

    def test_pending_read_records_the_observed_head_once(self):
        store = MemoryStore(LedgerSnapshot((waiting_task(),)))

        class Reader:
            def read(self, **kwargs):
                return replace(rejection(), review_decision="")

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.pending_task_ids, ("task-original",))
        record = next(item for item in store.snapshot.tasks if item.task_id == "task-original")
        self.assertEqual(decode_review_checkpoint(record.checkpoint).observed_head_sha, HEAD)
        saves_after_first = store.saves
        reconcile_review_once(store, Reader())
        self.assertEqual(store.saves, saves_after_first, "an unchanged head must not rewrite the ledger")


def blocked_task(reason="PR commit parent does not match the tested review checkpoint; operator reconciliation required"):
    return replace(waiting_task(), status=TaskStatus.BLOCKED, last_error=reason)


def merged(**overrides):
    values = dict(
        pr_state="closed", merged=True, review_decision="approved",
        published_tree_sha="e" * 40,
        independent_review=IndependentReview(
            reviewer_id="trusted-auditor", reviewer_role="auditor",
            reviewed_sha=HEAD, decision="approved",
        ),
    )
    values.update(overrides)
    return rejection(**values)


class BlockedReviewRecheckTests(unittest.TestCase):
    """A block caused by pull request state must not outlive that state."""

    def test_a_merged_pull_request_settles_the_blocked_record(self):
        store = MemoryStore(LedgerSnapshot((blocked_task(),), ()))

        class Reader:
            def read(self, **kwargs):
                return merged()

            def merge_state(self, **kwargs):
                return "merged"

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.completed_task_ids, ("task-original",))
        settled = next(item for item in store.snapshot.tasks if item.task_id == "task-original")
        self.assertEqual(settled.status, TaskStatus.COMPLETED)
        self.assertNotEqual(settled.last_error, blocked_task().last_error)

    def test_an_open_pull_request_keeps_the_block_untouched(self):
        store = MemoryStore(LedgerSnapshot((blocked_task(),), ()))

        class Reader:
            def read(self, **kwargs):
                raise AssertionError("an open pull request needs no evidence read")

            def merge_state(self, **kwargs):
                return "open"

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.blocked_task_ids, ("task-original",))
        self.assertEqual(store.saves, 0, "an unchanged block must not rewrite the ledger")
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.BLOCKED)

    def test_an_unprovable_merge_becomes_terminal_instead_of_staying_blocked(self):
        store = MemoryStore(LedgerSnapshot((blocked_task(),), ()))

        class Reader:
            def read(self, **kwargs):
                return merged(
                    check_runs=(CheckEvidence("unit-tests", HEAD, "completed", "failure"),),
                )

            def merge_state(self, **kwargs):
                return "merged"

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.failed_task_ids, ("task-original",))
        failed = next(item for item in store.snapshot.tasks if item.task_id == "task-original")
        self.assertEqual(failed.status, TaskStatus.FAILED)
        self.assertIn("operator reconciliation required", failed.last_error)

    def test_a_closed_unmerged_pull_request_requeues_the_task(self):
        store = MemoryStore(LedgerSnapshot((blocked_task(),), ()))

        class Reader:
            def read(self, **kwargs):
                return merged(pr_state="closed", merged=False)

            def merge_state(self, **kwargs):
                return "closed"

        reconcile_review_once(store, Reader())
        requeued = next(item for item in store.snapshot.tasks if item.task_id == "task-original")
        self.assertEqual(requeued.status, TaskStatus.QUEUED)
        self.assertEqual(requeued.checkpoint, "")
        self.assertEqual(requeued.attempts, 1)
        # The checkpoint is cleared so the work can be dispatched again, but the
        # pull request it was bound to stays named in the record.
        self.assertIn("PR #42", requeued.last_error)
        self.assertEqual(requeued.attempt_history, ("attempt=1;failure=invalid_output",))

    def test_a_closed_unmerged_pull_request_requeues_even_with_matching_evidence(self):
        store = MemoryStore(LedgerSnapshot((blocked_task(),), ()))

        class Reader:
            def read(self, **kwargs):
                return merged(pr_state="closed", merged=False, published_tree_sha=TREE)

            def merge_state(self, **kwargs):
                return "closed"

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.completed_task_ids, ())
        requeued = next(item for item in store.snapshot.tasks if item.task_id == "task-original")
        self.assertEqual(requeued.status, TaskStatus.QUEUED)
        self.assertIn("closed without merge", requeued.last_error)

    def test_an_open_pull_request_with_incomplete_checks_stays_blocked(self):
        """The lifecycle gate runs before the check gate, so open PRs never fail."""
        store = MemoryStore(LedgerSnapshot((blocked_task(),), ()))

        class Reader:
            def read(self, **kwargs):
                raise AssertionError("an open pull request is not re-read")

            def merge_state(self, **kwargs):
                return "open"

            def checks_incomplete(self, **kwargs):
                return True

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.blocked_task_ids, ("task-original",))
        self.assertEqual(result.failed_task_ids, ())
        self.assertEqual(store.saves, 0)
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.BLOCKED)

    def test_a_reader_without_merge_state_never_reopens_a_block(self):
        """Reopening needs a lifecycle reader; its absence is not an error."""
        store = MemoryStore(LedgerSnapshot((blocked_task(),), ()))

        class Reader:
            def read(self, **kwargs):
                raise AssertionError("no lifecycle reader means no re-examination")

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.blocked_task_ids, ("task-original",))
        self.assertEqual(store.saves, 0)

    def test_a_provider_block_is_never_reopened(self):
        task = blocked_task(
            "A configured provider or GitHub API is temporarily rate limited",
        )
        store = MemoryStore(LedgerSnapshot((task,), ()))
        result = reconcile_review_once(store, type("R", (), {"read": lambda self, **kw: merged()})())
        self.assertEqual(result.completed_task_ids, ())
        self.assertEqual(store.saves, 0)

    def test_a_merged_record_without_usable_evidence_becomes_terminal(self):
        task = blocked_task(
            "Merged pull request lacks valid exact-head completion evidence; "
            "operator reconciliation required",
        )
        store = MemoryStore(LedgerSnapshot((task,), ()))

        class Reader:
            def read(self, **kwargs):
                return merged(published_tree_sha=TREE, tested_tree_sha="f" * 40)

            def merge_state(self, **kwargs):
                return "merged"

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.failed_task_ids, ("task-original",))
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.FAILED)


REVIEW_ONLY_REPOSITORY = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"


def review_only_task(status=TaskStatus.AWAITING_REVIEW, last_error=""):
    checkpoint = encode_review_checkpoint(ReviewCheckpoint(
        repository=REVIEW_ONLY_REPOSITORY, pull_request=42,
        tested_base_sha=BASE, tested_tree_sha=TREE,
        required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
    ))
    return Task(
        task_id="external-pr-review-control-plane-42",
        repository=REVIEW_ONLY_REPOSITORY,
        title="Independent review and guarded merge for PR #42",
        priority=1,
        work_items=(WorkItem("review-pr-42", "Review exact PR snapshot", ("src/feature.py",),
                             ("Review only the exact PR head",)),),
        acceptance_criteria=("Review-only ledger record",),
        status=status, checkpoint=checkpoint, role="evidence_review",
        max_attempts=1, last_error=last_error,
    )


class TerminalSettlementBoundTests(unittest.TestCase):
    """One pass settles a bounded slice so the read budget is never exhausted."""

    def _store(self, count):
        tasks = tuple(
            replace(
                review_only_task(
                    status=TaskStatus.BLOCKED,
                    last_error=REVIEW_ONLY_REPAIR_BLOCK_REASON,
                ),
                task_id=f"external-pr-review-control-plane-{number}",
                checkpoint=encode_review_checkpoint(ReviewCheckpoint(
                    repository=REVIEW_ONLY_REPOSITORY, pull_request=number,
                    tested_base_sha=BASE, tested_tree_sha=TREE,
                    required_checks=("unit-tests",), auditor_logins=("trusted-auditor",),
                )),
            )
            for number in range(100, 100 + count)
        )
        return MemoryStore(LedgerSnapshot(tasks, ()))

    def test_a_pass_settles_only_its_slice_and_the_next_pass_continues(self):
        store = self._store(7)

        class Reader:
            def read(self, **kwargs):
                return merged(repository=REVIEW_ONLY_REPOSITORY)

        first = reconcile_review_once(store, Reader())
        self.assertEqual(
            len(first.completed_task_ids) + len(first.failed_task_ids), 5,
        )
        self.assertEqual(
            sum(1 for item in store.snapshot.tasks if item.status is TaskStatus.BLOCKED), 2,
        )

        second = reconcile_review_once(store, Reader())
        self.assertEqual(
            len(second.completed_task_ids) + len(second.failed_task_ids), 2,
        )
        self.assertEqual(
            sum(1 for item in store.snapshot.tasks if item.status is TaskStatus.BLOCKED), 0,
        )


class ReviewOnlyRepairRoutingTests(unittest.TestCase):
    def test_a_review_only_changes_request_keeps_the_record_in_the_review_queue(self):
        store = MemoryStore(LedgerSnapshot((review_only_task(),), ()))

        class Reader:
            def read(self, **kwargs):
                return rejection(
                    repository=REVIEW_ONLY_REPOSITORY,
                    review_findings=(ReviewFinding(
                        finding_id="1", reviewer_id="trusted-auditor",
                        reviewed_sha=HEAD, path="src/feature.py",
                        body="Please handle the missing-value case.",
                    ),),
                )

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.repair_task_ids, ())
        self.assertEqual(result.blocked_task_ids, ())
        self.assertEqual(result.pending_task_ids, ("external-pr-review-control-plane-42",))
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.AWAITING_REVIEW)
        self.assertEqual(store.snapshot.tasks[0].last_error, "")

    def test_a_misrouted_repair_block_returns_to_the_queue_for_the_same_checkpoint(self):
        blocked = review_only_task(
            status=TaskStatus.BLOCKED,
            last_error=REVIEW_ONLY_REPAIR_BLOCK_REASON,
        )
        snapshot = LedgerSnapshot((blocked,), ())
        updated, registered = _append_external_review_candidate(snapshot, review_only_task())
        self.assertTrue(registered)
        self.assertEqual(updated.tasks[0].status, TaskStatus.AWAITING_REVIEW)
        self.assertEqual(updated.tasks[0].last_error, "")

    def test_a_misrouted_block_settles_once_its_pull_request_closed(self):
        blocked = review_only_task(
            status=TaskStatus.BLOCKED,
            last_error=REVIEW_ONLY_REPAIR_BLOCK_REASON,
        )
        store = MemoryStore(LedgerSnapshot((blocked,), ()))

        class Reader:
            def read(self, **kwargs):
                return rejection(
                    repository=REVIEW_ONLY_REPOSITORY,
                    pr_state="closed", merged=False,
                )

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.failed_task_ids, ("external-pr-review-control-plane-42",))
        self.assertEqual(result.blocked_task_ids, ())
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.FAILED)
        self.assertIn("closed without merge", store.snapshot.tasks[0].last_error)

    def test_a_misrouted_block_settles_against_the_merged_evidence(self):
        blocked = review_only_task(
            status=TaskStatus.BLOCKED,
            last_error=REVIEW_ONLY_REPAIR_BLOCK_REASON,
        )
        store = MemoryStore(LedgerSnapshot((blocked,), ()))

        class Reader:
            def merge_state(self, **kwargs):
                return "merged"

            def read(self, **kwargs):
                return merged(repository=REVIEW_ONLY_REPOSITORY)

        result = reconcile_review_once(store, Reader())
        self.assertEqual(result.completed_task_ids, ("external-pr-review-control-plane-42",))
        self.assertEqual(result.blocked_task_ids, ())
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.COMPLETED)
        self.assertEqual(store.snapshot.tasks[0].last_error, "")

    def test_a_misrouted_block_on_an_open_pull_request_stays_blocked(self):
        blocked = review_only_task(
            status=TaskStatus.BLOCKED,
            last_error=REVIEW_ONLY_REPAIR_BLOCK_REASON,
        )
        store = MemoryStore(LedgerSnapshot((blocked,), ()))

        class Reader:
            def read(self, **kwargs):
                return rejection(repository=REVIEW_ONLY_REPOSITORY, pr_state="open")

        result = reconcile_review_once(store, Reader())
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.BLOCKED)
        self.assertEqual(store.saves, 0, "an open pull request must not rewrite the ledger")

    def test_other_blocks_are_never_revived_by_intake(self):
        blocked = review_only_task(
            status=TaskStatus.BLOCKED,
            last_error="Review checkpoint is invalid; operator repair required",
        )
        snapshot = LedgerSnapshot((blocked,), ())
        updated, _ = _append_external_review_candidate(snapshot, review_only_task())
        # A genuine verdict stays blocked; only a new evidence generation may
        # be appended beside it.
        self.assertEqual(updated.tasks[0].status, TaskStatus.BLOCKED)
        self.assertEqual(
            updated.tasks[0].last_error,
            "Review checkpoint is invalid; operator repair required",
        )

    def test_an_active_record_for_the_pull_request_is_not_duplicated(self):
        active = review_only_task()
        snapshot = LedgerSnapshot((active,), ())
        updated, registered = _append_external_review_candidate(snapshot, review_only_task())
        self.assertFalse(registered)
        self.assertEqual(len(updated.tasks), 1)
