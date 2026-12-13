from __future__ import annotations

import unittest

from openfooty_agents.coordinator.intake import enqueue_task
from openfooty_agents.coordinator.ledger import LedgerConflictError, LedgerSnapshot, decode_snapshot, encode_snapshot
from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem


REPOSITORY = "OpenFooty-Data-Engine/football-prediction-app"
SANDBOX_REPOSITORY = "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"


class MemoryStore:
    def __init__(self, snapshot=None):
        self.snapshot = snapshot or LedgerSnapshot(())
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


def make_task(task_id="task-bulk", count=5):
    items = tuple(
        WorkItem(
            f"item-{index}", f"Independent change {index}",
            (f"src/module_{index}.py",), ("Focused test passes",),
        )
        for index in range(count)
    )
    return Task(
        task_id=task_id,
        repository=REPOSITORY,
        title="Bounded multi-part change",
        priority=2,
        work_items=items,
        acceptance_criteria=("All chunks meet their criteria",),
    )


class TaskIntakeTests(unittest.TestCase):
    def test_accepts_only_the_sandbox_allowlisted_file(self):
        task = Task(
            task_id="sandbox-acceptance",
            repository=SANDBOX_REPOSITORY,
            title="Bounded sandbox acceptance task",
            priority=1,
            work_items=(WorkItem(
                "sandbox-test", "Update sandbox acceptance tests",
                ("tests/test_agent_sandbox.py",), ("Focused tests pass",),
            ),),
            acceptance_criteria=("Only the approved sandbox test file changes",),
        )
        store = MemoryStore()
        result = enqueue_task(store, task)
        self.assertTrue(result.created)
        self.assertEqual(result.task_ids, ("sandbox-acceptance",))
        self.assertEqual(store.snapshot.tasks[0].repository, SANDBOX_REPOSITORY)

        denied = Task(
            task_id="sandbox-denied",
            repository=SANDBOX_REPOSITORY,
            title="Attempt an unapproved path",
            priority=1,
            work_items=(WorkItem(
                "unsafe", "Edit an unapproved file",
                ("README.md",), ("Must be rejected",),
            ),),
            acceptance_criteria=("The allowlist is enforced",),
        )
        with self.assertRaisesRegex(ValueError, "access policy"):
            enqueue_task(MemoryStore(), denied)

    def test_accepts_new_organization_repositories_through_intake(self):
        actions = Task(
            task_id="actions-task",
            repository="OpenFooty-Data-Engine/OpenFooty-Agent-Actions",
            title="Exercise the actions tests",
            priority=2,
            work_items=(WorkItem(
                "actions-test", "Update action tests",
                ("tests/test_actions.py",), ("Focused tests pass",),
            ),),
            acceptance_criteria=("Only the approved action test changes",),
        )
        result = enqueue_task(MemoryStore(), actions)
        self.assertTrue(result.created)

        future = Task(
            task_id="future-task",
            repository="OpenFooty-Data-Engine/future-repository",
            title="Exercise a future repository",
            priority=2,
            work_items=(WorkItem(
                "future-test", "Add a future test",
                ("tests/test_future.py",), ("Focused tests pass",),
            ),),
            acceptance_criteria=("Only safe paths enter intake",),
        )
        self.assertTrue(enqueue_task(MemoryStore(), future).created)

        external = Task(
            task_id="external-task", repository="external/repository",
            title="Attempt an external repository", priority=2,
            work_items=(WorkItem("external", "Unsafe", ("tests/test_x.py",), ("safe",)),),
            acceptance_criteria=("Rejected",),
        )
        with self.assertRaisesRegex(ValueError, "approved project scope"):
            enqueue_task(MemoryStore(), external)

    def test_splits_bulk_task_into_small_queued_chunks_and_persists(self):
        store = MemoryStore()
        result = enqueue_task(store, make_task(count=5), max_items_per_task=2)
        self.assertTrue(result.created)
        self.assertEqual(result.split_count, 3)
        self.assertEqual(result.task_ids, ("task-bulk-01", "task-bulk-02", "task-bulk-03"))
        self.assertEqual(store.saves, 1)
        self.assertEqual([len(task.work_items) for task in store.snapshot.tasks], [2, 2, 1])
        self.assertTrue(all(task.status is TaskStatus.QUEUED for task in store.snapshot.tasks))
        self.assertTrue(all(not task.reconnaissance_sha and not task.reconnaissance_base_sha for task in store.snapshot.tasks))

    def test_identical_duplicate_intake_is_idempotent(self):
        store = MemoryStore()
        task = make_task(count=2)
        first = enqueue_task(store, task)
        second = enqueue_task(store, task)
        self.assertTrue(first.created)
        self.assertFalse(second.created)
        self.assertEqual(first.task_ids, second.task_ids)
        self.assertEqual(store.saves, 1)

    def test_conflicting_or_partially_existing_ids_are_rejected(self):
        store = MemoryStore()
        original = make_task(count=2)
        enqueue_task(store, original)
        changed = Task(
            task_id="task-bulk", repository=REPOSITORY, title="Different title",
            priority=2, work_items=original.work_items,
            acceptance_criteria=original.acceptance_criteria,
        )
        with self.assertRaisesRegex(ValueError, "already exists"):
            enqueue_task(store, changed)

    def test_partial_chunk_duplicate_is_rejected_without_partial_write(self):
        store = MemoryStore()
        existing_child = make_task(task_id="task-bulk-01-01", count=1)
        enqueue_task(store, existing_child)
        # Only the first child ID exists; intake must reject the whole bulk
        # submission rather than append the other chunks partially.
        bulk = make_task(task_id="task-bulk-01", count=5)
        with self.assertRaisesRegex(ValueError, "already exists"):
            enqueue_task(store, bulk, max_items_per_task=2)
        self.assertEqual(len(store.snapshot.tasks), 1)
        self.assertEqual(store.saves, 1)

    def test_rejects_paths_outside_repository_policy(self):
        item = WorkItem("unsafe", "Edit secret", (".env",), ("No secret exposure",))
        task = Task(
            task_id="unsafe-task", repository=REPOSITORY, title="Unsafe task",
            priority=1, work_items=(item,), acceptance_criteria=("safe",),
        )
        with self.assertRaisesRegex(ValueError, "access policy"):
            enqueue_task(MemoryStore(), task)

    def test_rejects_stale_scan_or_execution_state_at_intake(self):
        task = make_task(count=1)
        stale = Task(
            task_id=task.task_id, repository=task.repository, title=task.title,
            priority=task.priority, work_items=task.work_items,
            acceptance_criteria=task.acceptance_criteria,
            reconnaissance_sha="a" * 64,
            reconnaissance_base_sha="b" * 40,
        )
        with self.assertRaisesRegex(ValueError, "stale scan"):
            enqueue_task(MemoryStore(), stale)

    def test_rejects_oversized_path_scope_and_invalid_chunk_size(self):
        items = tuple(
            WorkItem(f"item-{index}", "Large path set",
                     tuple(f"src/{index}_{part}.py" for part in range(4)),
                     ("Tests pass",))
            for index in range(4)
        )
        task = Task(
            task_id="too-many-paths", repository=REPOSITORY, title="Too many paths",
            priority=1, work_items=items, acceptance_criteria=("safe",),
        )
        with self.assertRaisesRegex(ValueError, "path scope"):
            enqueue_task(MemoryStore(), task)
        with self.assertRaises(ValueError):
            enqueue_task(MemoryStore(), make_task(count=1), max_items_per_task=0)

    def test_cas_conflict_reloads_and_preserves_concurrent_task_intake(self):
        concurrent = make_task(task_id="other-worker-task", count=1)
        class ConflictOnceStore(MemoryStore):
            def __init__(self):
                super().__init__()
                self.conflicted = False
            def save(self, snapshot, expected_blob_sha):
                if not self.conflicted:
                    self.conflicted = True
                    self.snapshot = decode_snapshot(encode_snapshot(LedgerSnapshot((concurrent,))))
                    self.blob_sha = "external-v2"
                    raise LedgerConflictError("CAS conflict")
                return super().save(snapshot, expected_blob_sha)

        store = ConflictOnceStore()
        result = enqueue_task(store, make_task(task_id="new-task", count=1))
        self.assertTrue(result.created)
        self.assertEqual({task.task_id for task in store.snapshot.tasks},
                         {"other-worker-task", "new-task"})
        self.assertEqual(store.saves, 1)


    def test_rejects_tasks_for_the_review_only_control_plane(self):
        task = Task(
            task_id="control-plane-intake",
            repository="OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents",
            title="Attempt control-plane intake",
            priority=1,
            work_items=(WorkItem(
                "control-plane", "Change control plane",
                ("openfooty_agents/coordinator/intake.py",), ("Rejected",),
            ),),
            acceptance_criteria=("Rejected",),
        )
        with self.assertRaisesRegex(ValueError, "Review-only"):
            enqueue_task(MemoryStore(), task)


if __name__ == "__main__":
    unittest.main()
