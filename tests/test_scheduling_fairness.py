import json
import unittest
from datetime import datetime, timedelta, timezone

from openfooty_agents.coordinator.intake import enqueue_task, parse_task_definition
from openfooty_agents.coordinator.ledger import (
    LedgerSnapshot, decode_snapshot, encode_snapshot,
)
from openfooty_agents.integrations.github_ledger import LedgerVersion
from openfooty_agents.coordinator.monitor import queued_age_report
from openfooty_agents.coordinator.scheduler import (
    AGING_WINDOW_SECONDS, Task, TaskStatus, WorkItem, effective_priority,
    queued_age_seconds, select_ready_tasks, validate_task,
)

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)


def make_task(task_id, priority=5, paths=None, created_at="", status=TaskStatus.QUEUED):
    item = WorkItem(task_id + "-item", "Implement one isolated change",
                    tuple(paths or (f"src/{task_id}.py",)), ("Focused tests pass",))
    return Task(task_id, "OpenFooty-Data-Engine/football-prediction-app",
                task_id, priority, (item,), ("Acceptance criteria pass",),
                status=status, created_at=created_at)


def hours_ago(hours):
    return (NOW - timedelta(hours=hours)).isoformat(timespec="seconds")


class AgingTests(unittest.TestCase):
    """A steady stream of new high-priority work must not starve the queue."""

    def test_priority_still_wins_within_one_aging_window(self):
        old_low = make_task("old-low", priority=3, created_at=hours_ago(1))
        new_high = make_task("new-high", priority=1, created_at=hours_ago(0))
        selected = select_ready_tasks((old_low, new_high), now=NOW)
        self.assertEqual([task.task_id for task in selected], ["new-high"])

    def test_a_task_waiting_two_windows_overtakes_a_fresh_higher_band(self):
        starved = make_task("starved", priority=3, created_at=hours_ago(13))
        fresh = make_task("fresh", priority=2, created_at=hours_ago(0))
        selected = select_ready_tasks((fresh, starved), now=NOW)
        self.assertEqual([task.task_id for task in selected], ["starved"])
        self.assertEqual(effective_priority(starved, NOW), 1)
        self.assertEqual(effective_priority(fresh, NOW), 2)

    def test_aging_never_promotes_above_the_top_band(self):
        ancient = make_task("ancient", priority=5, created_at=hours_ago(24 * 30))
        self.assertEqual(effective_priority(ancient, NOW), 1)

    def test_the_oldest_task_wins_a_tie_inside_one_band(self):
        older = make_task("older", priority=2, created_at=hours_ago(2))
        newer = make_task("newer", priority=2, created_at=hours_ago(1))
        selected = select_ready_tasks((newer, older), now=NOW)
        self.assertEqual([task.task_id for task in selected], ["older"])

    def test_tasks_without_a_timestamp_keep_their_stated_priority(self):
        legacy = make_task("legacy", priority=4)
        self.assertEqual(effective_priority(legacy, NOW), 4)
        self.assertIsNone(queued_age_seconds(legacy, NOW))

    def test_an_invalid_timestamp_is_rejected_at_the_boundary(self):
        for value in ("yesterday", "2026-12-12T12:00:00", "2026-12-12"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_task(make_task("bad", created_at=value))

    def test_a_naive_reference_time_is_refused(self):
        with self.assertRaises(ValueError):
            queued_age_seconds(make_task("t", created_at=hours_ago(1)), datetime(2026, 12, 12, 12, 0))

    def test_the_window_is_the_documented_six_hours(self):
        self.assertEqual(AGING_WINDOW_SECONDS, 6 * 3600)


class CreatedAtPersistenceTests(unittest.TestCase):
    def test_the_timestamp_survives_a_ledger_round_trip(self):
        task = make_task("persisted", created_at=hours_ago(3))
        encoded = encode_snapshot(LedgerSnapshot((task,), ()))
        decoded = decode_snapshot(encoded)
        self.assertEqual(decoded.tasks[0].created_at, task.created_at)

    def test_legacy_records_without_a_timestamp_still_decode(self):
        task = make_task("legacy")
        encoded = encode_snapshot(LedgerSnapshot((task,), ()))
        self.assertIn('"created_at":""', encoded)
        self.assertEqual(decode_snapshot(encoded).tasks[0].created_at, "")

    def test_intake_stamps_a_creation_time(self):
        raw = (
            '{"task_id": "stamped", "repository": "OpenFooty-Data-Engine/football-prediction-app",'
            ' "title": "Do a thing", "priority": 2,'
            ' "work_items": [{"item_id": "i1", "title": "One", "paths": ["src/a.py"],'
            ' "acceptance_criteria": ["tests pass"]}],'
            ' "acceptance_criteria": ["tests pass"]}'
        )
        task = parse_task_definition(raw)
        self.assertIsNotNone(queued_age_seconds(task))

    def test_resubmitting_the_same_definition_stays_idempotent(self):
        raw = (
            '{"task_id": "idem", "repository": "OpenFooty-Data-Engine/football-prediction-app",'
            ' "title": "Do a thing", "priority": 2,'
            ' "work_items": [{"item_id": "i1", "title": "One", "paths": ["src/a.py"],'
            ' "acceptance_criteria": ["tests pass"]}],'
            ' "acceptance_criteria": ["tests pass"]}'
        )

        class Store:
            def __init__(self):
                self.snapshot = LedgerSnapshot((), ())
                self.blob_sha = "blob-1"

            def load(self):
                return LedgerVersion(self.snapshot, self.blob_sha, "commit-1")

            def save(self, snapshot, expected_blob_sha):
                assert expected_blob_sha == self.blob_sha
                self.snapshot = snapshot
                self.blob_sha = "blob-2"
                return LedgerVersion(snapshot, self.blob_sha, "commit-2")

        store = Store()
        first = enqueue_task(store, parse_task_definition(raw))
        second = enqueue_task(store, parse_task_definition(raw))
        self.assertTrue(first.created)
        self.assertFalse(second.created, "a fresh stamp must not look like a changed definition")
        self.assertEqual(len(store.snapshot.tasks), 1)


class QueuedAgeReportTests(unittest.TestCase):
    def test_reports_the_oldest_queued_wait(self):
        snapshot = LedgerSnapshot((
            make_task("waiting", created_at=hours_ago(7)),
            make_task("newer", created_at=hours_ago(1)),
            make_task("running", created_at=hours_ago(9), status=TaskStatus.RUNNING),
        ), ())
        report = queued_age_report(snapshot, NOW)
        self.assertEqual(report["queued_tasks"], 2)
        self.assertEqual(report["oldest_queued_age_seconds"], 7 * 3600)

    def test_an_empty_queue_reports_no_age(self):
        self.assertEqual(
            queued_age_report(LedgerSnapshot((), ()), NOW),
            {"queued_tasks": 0, "oldest_queued_age_seconds": None},
        )


if __name__ == "__main__":
    unittest.main()
