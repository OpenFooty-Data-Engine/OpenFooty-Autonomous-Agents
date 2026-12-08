from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import unittest

from openfooty_agents.coordinator.completion import (
    CheckEvidence, CompletionEvidence, IndependentReview, completion_evidence_errors,
)
from openfooty_agents.coordinator.intake import enqueue_task, parse_task_definition
from openfooty_agents.coordinator.ledger import LedgerSnapshot, decode_snapshot, encode_snapshot
from openfooty_agents.coordinator.review import (
    ReviewCheckpoint, decode_review_checkpoint, encode_review_checkpoint,
    _evidence_matches_checkpoint,
)
from openfooty_agents.coordinator.runtime import run_cycle
from openfooty_agents.coordinator.scheduler import TaskStatus
from openfooty_agents.coordinator.worker import ExecutionOutcome


NOW = datetime(2026, 12, 6, 18, 0, tzinfo=timezone.utc)
REPOSITORY = "OpenFooty-Data-Engine/football-prediction-app"
BASE_SHA = "b" * 40
TESTED_TREE = "c" * 40
PR_HEAD = "d" * 40


class MemoryStore:
    """CAS-aware test ledger matching the production store contract."""

    def __init__(self):
        self.snapshot = LedgerSnapshot(())
        self.blob_sha = "initial"
        self.writes = 0

    def load(self):
        return type("Version", (), {
            "snapshot": self.snapshot, "blob_sha": self.blob_sha,
        })()

    def save(self, snapshot, expected_blob_sha):
        if expected_blob_sha != self.blob_sha:
            raise RuntimeError("CAS conflict")
        self.snapshot = decode_snapshot(encode_snapshot(snapshot))
        self.writes += 1
        self.blob_sha = f"version-{self.writes}"
        return self.load()


def safe_scan(task):
    report = {
        "schema_version": 1,
        "repository_root_name": "football-prediction-app",
        "repository": task.repository,
        "git": {"head_sha": BASE_SHA, "working_tree_status": ""},
        "inventory": [{"path": "src/agent_acceptance.py", "kind": "file"}],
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


def make_checkpoint():
    return encode_review_checkpoint(ReviewCheckpoint(
        repository=REPOSITORY,
        pull_request=42,
        tested_base_sha=BASE_SHA,
        tested_tree_sha=TESTED_TREE,
        required_checks=("unit-tests", "offline-runtime-acceptance"),
        auditor_logins=("trusted-auditor",),
    ))


def approved_evidence(**kwargs):
    return CompletionEvidence(
        repository=REPOSITORY,
        pull_request=42,
        pr_state="open",
        is_draft=False,
        merged=False,
        author_id="engineering-agent",
        pr_head_sha=PR_HEAD,
        tested_base_sha=BASE_SHA,
        tested_tree_sha=TESTED_TREE,
        published_tree_sha=TESTED_TREE,
        required_checks=("unit-tests", "offline-runtime-acceptance"),
        check_runs=(
            CheckEvidence("unit-tests", PR_HEAD, "completed", "success"),
            CheckEvidence("offline-runtime-acceptance", PR_HEAD, "completed", "success"),
        ),
        independent_review=IndependentReview(
            "trusted-auditor", "auditor", PR_HEAD, "approved",
        ),
    )


class ControlledOfflineLifecycleAcceptance(unittest.TestCase):
    """Exercise intake -> scan -> claim -> review wait -> exact-head settlement.

    Provider, GitHub, publisher and worker isolation boundaries are deterministic
    fakes here. This validates control-plane ordering and evidence gates only; it
    is not a production-provider or OS-sandbox acceptance test.
    """

    def test_task_reaches_review_then_completes_only_with_exact_head_evidence(self):
        store = MemoryStore()
        task = parse_task_definition(json.dumps({
            "task_id": "offline-e2e-task",
            "repository": REPOSITORY,
            "title": "Exercise the offline coordinator lifecycle",
            "priority": 1,
            "work_items": [{
                "item_id": "offline-e2e-item",
                "title": "Run a bounded integration acceptance",
                "paths": ["src/agent_acceptance.py"],
                "acceptance_criteria": ["Coordinator lifecycle is evidence-gated"],
            }],
            "acceptance_criteria": ["Task is completed only after trusted exact-head evidence"],
        }))
        queued = enqueue_task(store, task)
        self.assertTrue(queued.created)
        self.assertEqual(len(store.snapshot.tasks), 1)
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.QUEUED)

        checkpoint = make_checkpoint()
        calls = []

        class PendingReader:
            def read(self, **kwargs):
                calls.append("review-read")
                raise RuntimeError("PR evidence is not available yet")

        def scanner(selected):
            calls.append("reconnaissance")
            return safe_scan(selected)

        def executor(selected):
            calls.append("executor")
            self.assertEqual(selected.reconnaissance_base_sha, BASE_SHA)
            self.assertTrue(selected.reconnaissance_sha)
            return ExecutionOutcome(
                False, message="PR published; waiting for required checks and auditor",
                awaiting_review=True, checkpoint=checkpoint,
            )

        first = run_cycle(
            store, executor, PendingReader(), scanner,
            owner="offline-worker", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(first.dispatch.status, TaskStatus.AWAITING_REVIEW.value)
        self.assertEqual(first.reconnaissance.base_sha, BASE_SHA)
        waiting = store.snapshot.tasks[0]
        self.assertEqual(waiting.status, TaskStatus.AWAITING_REVIEW)
        self.assertTrue(waiting.checkpoint)
        self.assertEqual(calls, ["reconnaissance", "executor"])

        evidence = approved_evidence()
        decoded_checkpoint = decode_review_checkpoint(checkpoint)
        self.assertEqual(completion_evidence_errors(evidence), ())
        self.assertTrue(_evidence_matches_checkpoint(evidence, decoded_checkpoint))
        reader_args = []

        class ApprovedReader:
            def read(self, **kwargs):
                calls.append("approved-evidence-read")
                reader_args.append(kwargs)
                return evidence

        second = run_cycle(
            store,
            lambda _: self.fail("A published PR must not be regenerated while awaiting review"),
            ApprovedReader(),
            lambda _: self.fail("No queued task should be rescanned after review-only settlement"),
            owner="offline-worker",
            now=NOW,
            clock=lambda: NOW,
        )
        self.assertEqual(reader_args[0]["repository"], REPOSITORY)
        self.assertEqual(reader_args[0]["pull_request"], 42)
        self.assertEqual(reader_args[0]["tested_base_sha"], BASE_SHA)
        self.assertEqual(second.review.completed_task_ids, ("offline-e2e-task",))
        self.assertEqual(second.dispatch.status, "idle")
        completed = store.snapshot.tasks[0]
        self.assertEqual(completed.status, TaskStatus.COMPLETED)
        self.assertEqual(completed.checkpoint, checkpoint)
        self.assertEqual(calls, [
            "reconnaissance", "executor", "approved-evidence-read",
        ])


if __name__ == "__main__":
    unittest.main()
