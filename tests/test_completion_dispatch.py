import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from openfooty_agents.coordinator.completion_executor import CompletionInvestigationExecutor
from openfooty_agents.coordinator.ledger import LedgerConflictError, LedgerSnapshot, decode_snapshot, encode_snapshot
from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem, attach_reconnaissance
from openfooty_agents.coordinator.worker import ExecutionOutcome, dispatch_once
from openfooty_agents.providers.routing import FailureKind

NOW = datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc)
SCAN = "a" * 64
SCAN_BASE = "b" * 40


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


def _completion_task():
    task = Task(
        task_id="completion-1",
        repository="OpenFooty-Data-Engine/OpenFooty-Data-Engine",
        title="Complete missing fixture fields",
        priority=2,
        role="data_completion",
        work_items=(WorkItem("item-1", "Investigate missing venue", ("data/processed",), ("Candidate written",)),),
        acceptance_criteria=("Candidates are validated",),
    )
    return attach_reconnaissance(task, SCAN, SCAN_BASE)


def _item():
    return {
        "dataset": "fixtures",
        "entity_key": "f1",
        "field_name": "venue",
        "state": "MISSING",
        "current_value": "",
        "observed_values": [],
        "abstain_reason": "",
    }


def _envelope():
    return {
        "proposed_value": "Emirates Stadium",
        "source_url": "https://www.premierleague.com/match/1",
        "retrieved_at_utc": "2026-12-13T00:00:00Z",
        "quoted_evidence": "Venue: Emirates Stadium",
        "confidence": 0.9,
    }


class CompletionDispatchTests(unittest.TestCase):
    def test_data_completion_settles_on_a_content_addressed_artifact(self):
        store = MemoryStore(LedgerSnapshot((_completion_task(),)))
        outcome = ExecutionOutcome(
            True, artifact_kind="completion_candidates", artifact_sha256="d" * 64,
        )
        result = dispatch_once(
            store, lambda selected: outcome, owner="worker", now=NOW, clock=lambda: NOW,
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(store.snapshot.tasks[0].status, TaskStatus.COMPLETED)

    def test_data_completion_without_an_artifact_fails_closed(self):
        store = MemoryStore(LedgerSnapshot((_completion_task(),)))
        result = dispatch_once(
            store, lambda selected: ExecutionOutcome(True),
            owner="worker", now=NOW, clock=lambda: NOW,
        )
        self.assertNotEqual(result.status, "completed")
        self.assertIn("failed", result.detail.casefold())

    def test_other_roles_still_require_pr_completion_evidence(self):
        store = MemoryStore(LedgerSnapshot((replace(_completion_task(), role="engineering"),)))
        result = dispatch_once(
            store,
            lambda selected: ExecutionOutcome(
                True, artifact_kind="completion_candidates", artifact_sha256="d" * 64,
            ),
            owner="worker", now=NOW, clock=lambda: NOW,
        )
        self.assertNotEqual(result.status, "completed")

    def test_executor_writes_artifacts_and_returns_a_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            queue_path = Path(directory) / "queue.json"
            queue_path.write_text(json.dumps({"items": [_item()]}), encoding="utf-8")
            executor = CompletionInvestigationExecutor(
                output_dir=directory,
                investigate=lambda prompt: json.dumps(_envelope()),
            )
            task = type("Task", (), {"role": "data_completion"})()
            with patch.dict(os.environ, {
                "OPENFOOTY_COMPLETION_QUEUE": str(queue_path),
                "OPENFOOTY_COMPLETION_OUTPUT": directory,
            }):
                outcome = executor(task)
        self.assertTrue(outcome.success)
        self.assertEqual(outcome.artifact_kind, "completion_candidates")
        self.assertEqual(len(outcome.artifact_sha256), 64)

    def test_executor_honours_the_configured_output_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            default_dir = Path(directory) / "default"
            configured_dir = Path(directory) / "configured"
            queue_path = Path(directory) / "queue.json"
            queue_path.write_text(json.dumps({"items": [_item()]}), encoding="utf-8")
            executor = CompletionInvestigationExecutor(
                output_dir=default_dir,
                investigate=lambda prompt: json.dumps(_envelope()),
            )
            task = type("Task", (), {"role": "data_completion"})()
            with patch.dict(os.environ, {
                "OPENFOOTY_COMPLETION_QUEUE": str(queue_path),
                "OPENFOOTY_COMPLETION_OUTPUT": str(configured_dir),
            }):
                outcome = executor(task)
            self.assertTrue(outcome.success)
            self.assertTrue((configured_dir / "completion_candidates.json").exists())
            self.assertFalse((default_dir / "completion_candidates.json").exists())

    def test_executor_rejects_other_roles(self):
        executor = CompletionInvestigationExecutor(
            output_dir="unused", investigate=lambda prompt: "{}",
        )
        task = type("Task", (), {"role": "engineering"})()
        outcome = executor(task)
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.failure_kind, FailureKind.PERMISSION)

    def test_executor_requires_a_configured_queue(self):
        executor = CompletionInvestigationExecutor(
            output_dir="unused", investigate=lambda prompt: "{}",
        )
        task = type("Task", (), {"role": "data_completion"})()
        with patch.dict(os.environ, {"OPENFOOTY_COMPLETION_QUEUE": ""}):
            outcome = executor(task)
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.failure_kind, FailureKind.CONFIGURATION)


if __name__ == "__main__":
    unittest.main()
