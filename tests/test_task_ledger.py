import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from openfooty_agents.coordinator.ledger import (
    LedgerSnapshot, claim_task, checkpoint_claim, decode_snapshot,
    encode_snapshot, finish_task, recover_expired_claims, renew_claim,
)
from openfooty_agents.coordinator.scheduler import (
    Task, TaskStatus, WorkItem, attach_reconnaissance,
)


NOW = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
SCAN_ID = "a" * 64
BASE_SHA = "b" * 40


def task(task_id="task-1", max_attempts=3):
    item = WorkItem("item-1", "Implement isolated change", ("src/example.py",),
                    ("Focused tests pass",))
    queued = Task(task_id, "OpenFooty-Data-Engine/football-prediction-app",
                  "Example task", 1, (item,), ("Acceptance criteria pass",),
                  max_attempts=max_attempts)
    return attach_reconnaissance(queued, SCAN_ID, BASE_SHA)


class TaskLedgerTests(unittest.TestCase):
    def test_reconnaissance_attachment_requires_full_commit_sha(self):
        item = WorkItem("item-1", "Implement isolated change", ("src/example.py",),
                        ("Focused tests pass",))
        queued = Task("task-unscanned", "OpenFooty-Data-Engine/football-prediction-app",
                      "Example", 1, (item,), ("Acceptance criteria pass",))
        with self.assertRaisesRegex(ValueError, "Git commit SHA"):
            attach_reconnaissance(queued, SCAN_ID, "short-sha")

    def test_claim_requires_repository_reconnaissance(self):
        item = WorkItem("item-1", "Implement isolated change", ("src/example.py",),
                        ("Focused tests pass",))
        unscanned = Task("task-unscanned", "OpenFooty-Data-Engine/football-prediction-app",
                         "Example", 1, (item,), ("Acceptance criteria pass",))
        with self.assertRaisesRegex(ValueError, "reconnaissance"):
            claim_task(LedgerSnapshot((unscanned,)), "task-unscanned", "agent-a", NOW, 300)

    def test_claim_checkpoint_and_complete(self):
        snapshot = claim_task(LedgerSnapshot((task(),)), "task-1", "agent-a", NOW, 300)
        self.assertEqual(snapshot.tasks[0].status, TaskStatus.RUNNING)
        self.assertEqual(snapshot.tasks[0].reconnaissance_sha, SCAN_ID)
        self.assertEqual(snapshot.tasks[0].reconnaissance_base_sha, BASE_SHA)
        snapshot = checkpoint_claim(snapshot, "task-1", "agent-a",
                                    "tests passed at exact SHA", NOW + timedelta(seconds=10))
        self.assertEqual(snapshot.tasks[0].checkpoint, "tests passed at exact SHA")
        snapshot = finish_task(snapshot, "task-1", "agent-a",
                               NOW + timedelta(seconds=20), True)
        self.assertEqual(snapshot.tasks[0].status, TaskStatus.COMPLETED)
        self.assertEqual(snapshot.claims, ())

    def test_active_path_lock_prevents_second_claim_even_after_stale_selection(self):
        active = claim_task(LedgerSnapshot((task("task-1"),)), "task-1", "agent-a", NOW, 300)
        conflicting = Task(
            "task-2", "OpenFooty-Data-Engine/football-prediction-app",
            "Conflicting task", 2,
            (WorkItem("item-2", "Edit same path", ("src/example.py",), ("Tests pass",)),),
            ("Acceptance criteria pass",),
        )
        conflicting = attach_reconnaissance(conflicting, SCAN_ID, BASE_SHA)
        snapshot = LedgerSnapshot(active.tasks + (conflicting,), active.claims)
        with self.assertRaisesRegex(ValueError, "paths conflict"):
            claim_task(snapshot, "task-2", "agent-b", NOW, 300)

    def test_active_claim_cannot_be_stolen(self):
        snapshot = claim_task(LedgerSnapshot((task(),)), "task-1", "agent-a", NOW, 300)
        with self.assertRaises(ValueError):
            claim_task(snapshot, "task-1", "agent-b", NOW + timedelta(seconds=20), 300)

    def test_expired_claim_is_recovered_and_can_be_reclaimed(self):
        snapshot = claim_task(LedgerSnapshot((task(),)), "task-1", "agent-a", NOW, 30)
        recovered = recover_expired_claims(snapshot, NOW + timedelta(seconds=31))
        self.assertEqual(recovered.tasks[0].status, TaskStatus.QUEUED)
        self.assertEqual(recovered.tasks[0].attempts, 1)
        self.assertEqual(recovered.claims, ())
        reclaimed = claim_task(recovered, "task-1", "agent-b",
                               NOW + timedelta(seconds=32), 30)
        self.assertEqual(reclaimed.tasks[0].owner, "agent-b")

    def test_expired_claim_exhausts_retry_budget(self):
        initial = task(max_attempts=1)
        snapshot = claim_task(LedgerSnapshot((initial,)), "task-1", "agent-a", NOW, 10)
        recovered = recover_expired_claims(snapshot, NOW + timedelta(seconds=11))
        self.assertEqual(recovered.tasks[0].status, TaskStatus.FAILED)
        self.assertEqual(recovered.tasks[0].attempts, 1)

    def test_expired_owner_cannot_checkpoint_or_complete(self):
        snapshot = claim_task(LedgerSnapshot((task(),)), "task-1", "agent-a", NOW, 10)
        late = NOW + timedelta(seconds=11)
        with self.assertRaises(ValueError):
            checkpoint_claim(snapshot, "task-1", "agent-a", "late checkpoint", late)
        with self.assertRaises(ValueError):
            finish_task(snapshot, "task-1", "agent-a", late, True)


    def test_renew_claim_extends_only_a_live_owner_lease(self):
        snapshot = claim_task(LedgerSnapshot((task(),)), "task-1", "agent-a", NOW, 30)
        renewed = renew_claim(snapshot, "task-1", "agent-a",
                              NOW + timedelta(seconds=20), 60)
        self.assertEqual(renewed.claims[0].claimed_at, snapshot.claims[0].claimed_at)
        self.assertEqual(
            datetime.fromisoformat(renewed.claims[0].expires_at),
            NOW + timedelta(seconds=80),
        )
        self.assertEqual(renewed.tasks[0].owner, "agent-a")

    def test_expired_or_wrong_owner_cannot_renew_claim(self):
        snapshot = claim_task(LedgerSnapshot((task(),)), "task-1", "agent-a", NOW, 10)
        with self.assertRaises(ValueError):
            renew_claim(snapshot, "task-1", "agent-b", NOW + timedelta(seconds=5), 30)
        with self.assertRaises(ValueError):
            renew_claim(snapshot, "task-1", "agent-a", NOW + timedelta(seconds=10), 30)

    def test_renew_claim_rejects_invalid_lease_duration(self):
        snapshot = claim_task(LedgerSnapshot((task(),)), "task-1", "agent-a", NOW, 30)
        for duration in (0, -1, True, 1.5):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                renew_claim(snapshot, "task-1", "agent-a", NOW + timedelta(seconds=1), duration)

    def test_task_agent_role_survives_ledger_round_trip_and_claim(self):
        assigned = replace(task(), role="data_validation")
        snapshot = claim_task(LedgerSnapshot((assigned,)), "task-1", "agent-a", NOW, 300)
        decoded = decode_snapshot(encode_snapshot(snapshot))
        self.assertEqual(decoded.tasks[0].role, "data_validation")

    def test_ledger_round_trip_is_deterministic(self):
        snapshot = claim_task(LedgerSnapshot((task(),)), "task-1", "agent-a", NOW, 300)
        encoded = encode_snapshot(snapshot)
        decoded = decode_snapshot(encoded)
        self.assertEqual(decoded.tasks[0].reconnaissance_sha, SCAN_ID)
        self.assertEqual(decoded.tasks[0].reconnaissance_base_sha, BASE_SHA)
        self.assertEqual(encode_snapshot(decoded), encoded)

    def test_in_place_repair_target_survives_ledger_round_trip(self):
        from openfooty_agents.coordinator.scheduler import TaskStatus, WorkItem, Task
        repair = Task(
            task_id="repair-task-42",
            repository="OpenFooty-Data-Engine/football-prediction-app",
            title="Repair reviewed PR",
            priority=1,
            work_items=(WorkItem("finding-1", "Fix reviewer finding", ("src/example.py",), ("Fix issue",)),),
            acceptance_criteria=("Fix issue",),
            repair_of="task-original",
            role="engineering2",
            repair_pull_request=42,
            repair_branch="agent/feature-branch",
            repair_head_sha="d" * 40,
            repair_pr_base_sha="b" * 40,
        )
        snapshot = LedgerSnapshot((repair,))
        restored = decode_snapshot(encode_snapshot(snapshot))
        self.assertEqual(restored.tasks[0].repair_pull_request, 42)
        self.assertEqual(restored.tasks[0].repair_branch, "agent/feature-branch")
        self.assertEqual(restored.tasks[0].repair_head_sha, "d" * 40)
        self.assertEqual(restored.tasks[0].repair_pr_base_sha, "b" * 40)

    def test_rejects_partial_or_malformed_in_place_repair_metadata(self):
        from openfooty_agents.coordinator.scheduler import Task, WorkItem, validate_task
        base = Task(
            task_id="repair-task-43",
            repository="OpenFooty-Data-Engine/football-prediction-app",
            title="Repair reviewed PR",
            priority=1,
            work_items=(WorkItem("finding-1", "Fix reviewer finding", ("src/example.py",), ("Fix issue",)),),
            acceptance_criteria=("Fix issue",),
            repair_of="task-original",
            role="engineering2",
            repair_pull_request=43,
        )
        with self.assertRaisesRegex(ValueError, "requires the PR number"):
            validate_task(base)
        invalid_branch = replace(
            base, repair_branch="../main", repair_head_sha="d" * 40,
            repair_pr_base_sha="b" * 40,
        )
        with self.assertRaisesRegex(ValueError, "branch name"):
            validate_task(invalid_branch)

    def test_malformed_or_unsupported_ledger_is_rejected(self):
        with self.assertRaises(ValueError):
            decode_snapshot("{bad json")
        with self.assertRaises(ValueError):
            decode_snapshot('{"version":99,"tasks":[],"claims":[]}')

if __name__ == "__main__":
    unittest.main()


class TaskPullRequestRecordTests(unittest.TestCase):
    """A settled task names its change without decoding a checkpoint."""

    def test_the_recorded_pull_request_survives_a_round_trip(self):
        from openfooty_agents.coordinator.scheduler import Task, WorkItem

        task = Task(
            task_id="issue-774", repository="OpenFooty-Data-Engine/football-prediction-app",
            title="Add a test", priority=2,
            work_items=(WorkItem("item-1", "Add a test", ("tests/a.py",), ("passes",)),),
            acceptance_criteria=("passes",), pull_request=10,
        )
        decoded = decode_snapshot(encode_snapshot(LedgerSnapshot((task,), ())))
        self.assertEqual(decoded.tasks[0].pull_request, 10)

    def test_a_task_without_a_pull_request_still_decodes(self):
        from openfooty_agents.coordinator.scheduler import Task, WorkItem

        task = Task(
            task_id="issue-775", repository="OpenFooty-Data-Engine/football-prediction-app",
            title="Add a test", priority=2,
            work_items=(WorkItem("item-1", "Add a test", ("tests/a.py",), ("passes",)),),
            acceptance_criteria=("passes",),
        )
        decoded = decode_snapshot(encode_snapshot(LedgerSnapshot((task,), ())))
        self.assertIsNone(decoded.tasks[0].pull_request)

    def test_an_impossible_pull_request_number_is_rejected(self):
        from openfooty_agents.coordinator.scheduler import Task, WorkItem, validate_task

        for value in (0, -1, True, "10"):
            task = Task(
                task_id="issue-776", repository="OpenFooty-Data-Engine/football-prediction-app",
                title="Add a test", priority=2,
                work_items=(WorkItem("item-1", "Add a test", ("tests/a.py",), ("passes",)),),
                acceptance_criteria=("passes",), pull_request=value,
            )
            with self.assertRaises(ValueError):
                validate_task(task)
