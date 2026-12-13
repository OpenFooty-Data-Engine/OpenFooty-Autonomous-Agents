import unittest
from dataclasses import replace

from openfooty_agents.coordinator.ledger import LedgerSnapshot
from openfooty_agents.coordinator.scheduler import TaskStatus
from openfooty_agents.coordinator.review import _build_repair_task
from openfooty_agents.recovery.repair_planner import (
    RepairRequest, enqueue_repair_task,
)
from openfooty_agents.coordinator.scheduler import Task, WorkItem, attach_reconnaissance

SCAN = "a" * 64
SCAN_BASE = "b" * 40


def queued_task(max_attempts=3, attempts=0):
    task = Task(
        task_id="task-1",
        repository="OpenFooty-Data-Engine/football-prediction-app",
        title="Bounded repair target",
        priority=1,
        work_items=(WorkItem("item-1", "Inspect module", ("module.py",), ("Tests pass",)),),
        acceptance_criteria=("Verified result",),
        max_attempts=max_attempts,
        attempts=attempts,
    )
    return attach_reconnaissance(task, SCAN, SCAN_BASE)


class RepairPlannerTests(unittest.TestCase):
    def exhausted_snapshot(self):
        original = replace(
            queued_task(max_attempts=2, attempts=2),
            status=TaskStatus.FAILED,
            owner=None,
        )
        return LedgerSnapshot((original,))

    def request(self, failure_kind="invalid_output", paths=("module.py",)):
        return RepairRequest(failure_kind, "unit-tests", paths)

    def test_creates_one_repair_child_and_requires_fresh_recon(self):
        plan = enqueue_repair_task(self.exhausted_snapshot(), "task-1", self.request())
        self.assertTrue(plan.created)
        repair = next(task for task in plan.snapshot.tasks if task.repair_of == "task-1")
        self.assertEqual(repair.status, TaskStatus.QUEUED)
        self.assertEqual(repair.reconnaissance_sha, "")
        self.assertEqual(repair.role, "testing_recovery")
        self.assertEqual(repair.max_attempts, 2)
        self.assertEqual(repair.work_items[0].paths, ("module.py",))

    def test_repair_planning_is_idempotent(self):
        first = enqueue_repair_task(self.exhausted_snapshot(), "task-1", self.request())
        second = enqueue_repair_task(first.snapshot, "task-1", self.request())
        self.assertFalse(second.created)
        self.assertEqual(first.repair_task_id, second.repair_task_id)
        self.assertEqual(len(second.snapshot.tasks), 2)

    def test_quota_and_configuration_failures_do_not_create_repairs(self):
        for kind in ("quota_exhausted", "configuration", "permission", "unknown"):
            with self.subTest(kind=kind):
                plan = enqueue_repair_task(
                    self.exhausted_snapshot(), "task-1", self.request(kind),
                )
                self.assertFalse(plan.created)
                self.assertEqual(len(plan.snapshot.tasks), 1)

    def test_repair_requires_exhausted_original_and_allowlisted_paths(self):
        snapshot = LedgerSnapshot((queued_task(max_attempts=3, attempts=1),))
        plan = enqueue_repair_task(snapshot, "task-1", self.request())
        self.assertFalse(plan.created)
        with self.assertRaises(ValueError):
            enqueue_repair_task(
                self.exhausted_snapshot(), "task-1",
                self.request(paths=("outside.py",)),
            )

    def test_recursive_repair_is_disabled(self):
        snapshot = self.exhausted_snapshot()
        original = snapshot.tasks[0]
        repair_parent = replace(original, repair_of="some-parent")
        snapshot = LedgerSnapshot((repair_parent,))
        plan = enqueue_repair_task(snapshot, "task-1", self.request())
        self.assertFalse(plan.created)
        self.assertIn("Recursive", plan.reason)


    def test_review_only_control_plane_cannot_enter_repair_dispatch(self):
        task = Task(
            task_id="control-plane-repair",
            repository="OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents",
            title="Attempt control-plane repair",
            priority=1,
            work_items=(WorkItem(
                "item", "Change control plane", ("module.py",), ("Tests pass",),
            ),),
            acceptance_criteria=("Rejected",),
        )
        with self.assertRaisesRegex(ValueError, "Review-only"):
            _build_repair_task(task, None, None, {})


if __name__ == "__main__":
    unittest.main()
