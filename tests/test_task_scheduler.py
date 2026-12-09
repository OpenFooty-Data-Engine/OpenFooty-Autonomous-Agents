import unittest

from openfooty_agents.providers.routing import FailureKind

from openfooty_agents.coordinator.scheduler import (
    Task, TaskStatus, WorkItem, apply_failure, checkpoint_task,
    select_ready_tasks, split_task, validate_task,
)


def make_task(task_id, priority=5, paths=("src/a.py",), dependencies=(), status=TaskStatus.QUEUED):
    item = WorkItem(task_id + "-item", "Implement one isolated change", tuple(paths),
                    ("Focused tests pass",))
    return Task(task_id, "OpenFooty-Data-Engine/football-prediction-app",
                task_id, priority, (item,), ("Acceptance criteria pass",),
                tuple(dependencies), status=status,
                reconnaissance_sha=("a" * 64 if status is TaskStatus.RUNNING else ""),
                reconnaissance_base_sha=("b" * 40 if status is TaskStatus.RUNNING else ""))


class TaskSchedulerTests(unittest.TestCase):
    def test_splits_only_at_independent_work_item_boundaries(self):
        task = make_task("bulk")
        task = Task(task.task_id, task.repository, task.title, task.priority,
                    tuple(WorkItem(f"item-{i}", f"item {i}", (f"src/{i}.py",),
                                   ("test passes",)) for i in range(5)),
                    task.acceptance_criteria)
        chunks = split_task(task, max_items=2)
        self.assertEqual([len(chunk.work_items) for chunk in chunks], [2, 2, 1])
        self.assertEqual([chunk.task_id for chunk in chunks], ["bulk-01", "bulk-02", "bulk-03"])
        self.assertTrue(all(chunk.status is TaskStatus.QUEUED for chunk in chunks))

    def test_scheduler_uses_priority_and_prevents_path_conflicts(self):
        high = make_task("high", priority=1, paths=("src/shared.py",))
        conflict = make_task("conflict", priority=2, paths=("src/shared.py",))
        other = make_task("other", priority=3, paths=("src/other.py",))
        selected = select_ready_tasks((other, conflict, high), max_concurrent=2)
        self.assertEqual([task.task_id for task in selected], ["high", "other"])

    def test_dependencies_and_running_owners_are_respected(self):
        waiting = make_task("waiting", priority=1, dependencies=("upstream",))
        running = make_task("running", status=TaskStatus.RUNNING, paths=("src/locked.py",))
        locked = make_task("locked", priority=2, paths=("src/locked.py",))
        selected = select_ready_tasks((waiting, running, locked), completed_ids=(), max_concurrent=2)
        self.assertEqual(selected, ())
        selected = select_ready_tasks((waiting, running, locked), completed_ids=("upstream",), max_concurrent=2)
        self.assertEqual([task.task_id for task in selected], ["waiting"])

    def test_cooldown_keeps_task_queued_without_consuming_attempt(self):
        task = make_task("cooldown")
        cooled = apply_failure(task, FailureKind.COOLDOWN, "all models cooling")
        self.assertEqual(cooled.status, TaskStatus.QUEUED)
        self.assertEqual(cooled.attempts, 0)
        self.assertIsNone(cooled.owner)
        self.assertEqual(cooled.attempt_history[-1], "attempt=0;failure=cooldown")

    def test_transient_failure_is_bounded(self):
        task = make_task("retry")
        first = apply_failure(task, "transient", "timeout")
        self.assertEqual((first.status, first.attempts), (TaskStatus.QUEUED, 1))
        exhausted = Task(first.task_id, first.repository, first.title, first.priority,
                         first.work_items, first.acceptance_criteria,
                         attempts=3, max_attempts=3)
        terminal = apply_failure(exhausted, "transient", "still timing out")
        self.assertEqual(terminal.status, TaskStatus.FAILED)


    def test_max_attempts_counts_total_failed_executions_exactly(self):
        task = make_task("exact-boundary")
        for failed_execution in range(1, 4):
            task = apply_failure(task, "transient", f"failure {failed_execution}")
            self.assertEqual(task.attempts, failed_execution)
            expected = TaskStatus.FAILED if failed_execution == 3 else TaskStatus.QUEUED
            self.assertEqual(task.status, expected)

    def test_quota_and_permission_failures_block_instead_of_looping(self):
        for failure in ("quota_exhausted", "permission", "configuration", "unknown"):
            result = apply_failure(make_task("blocked-" + failure), failure, "provider issue")
            self.assertEqual(result.status, TaskStatus.BLOCKED)

    def test_checkpoint_requires_verified_nonempty_value(self):
        task = make_task("checkpoint")
        updated = checkpoint_task(task, "tests passed; PR head abc123", owner="engineering-agent")
        self.assertEqual(updated.checkpoint, "tests passed; PR head abc123")
        self.assertEqual(updated.owner, "engineering-agent")
        with self.assertRaises(ValueError):
            checkpoint_task(task, "")

    def test_auditor_cannot_be_assigned_as_an_execution_task(self):
        task = make_task("auditor-role")
        invalid = Task(
            task.task_id, task.repository, task.title, task.priority,
            task.work_items, task.acceptance_criteria, role="auditor",
        )
        with self.assertRaisesRegex(ValueError, "auditor"):
            validate_task(invalid)

    def test_invalid_task_scope_is_rejected(self):
        task = make_task("bad")
        invalid = Task(task.task_id, "external/repo", task.title, task.priority,
                       task.work_items, task.acceptance_criteria)
        with self.assertRaises(ValueError):
            validate_task(invalid)

    def test_running_task_requires_scan_id_and_exact_base_sha(self):
        task = make_task("scanned", status=TaskStatus.RUNNING)
        invalid = Task(
            task.task_id, task.repository, task.title, task.priority,
            task.work_items, task.acceptance_criteria,
            status=TaskStatus.RUNNING, reconnaissance_sha="a" * 64,
        )
        with self.assertRaisesRegex(ValueError, "commit"):
            validate_task(invalid)

    def test_running_task_requires_scan_id(self):
        task = make_task("no-scan")
        invalid = Task(task.task_id, task.repository, task.title, task.priority,
                       task.work_items, task.acceptance_criteria, status=TaskStatus.RUNNING)
        with self.assertRaisesRegex(ValueError, "reconnaissance"):
            validate_task(invalid)

if __name__ == "__main__":
    unittest.main()
