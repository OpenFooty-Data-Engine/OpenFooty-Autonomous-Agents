"""Idempotent, bounded repair-task planning for exhausted test failures."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re

from openfooty_agents.coordinator.ledger import LedgerSnapshot, validate_snapshot
from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem, validate_task
from openfooty_agents.contracts.role_contract import Role


_CHECK_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _./:@()+-]{0,119}$")


@dataclass(frozen=True)
class RepairRequest:
    """Structured failure metadata; never store raw logs or provider responses."""

    failure_kind: str
    failed_check: str
    affected_paths: tuple[str, ...]


@dataclass(frozen=True)
class RepairPlan:
    snapshot: LedgerSnapshot
    repair_task_id: str | None
    created: bool
    reason: str


def enqueue_repair_task(
    snapshot: LedgerSnapshot,
    original_task_id: str,
    request: RepairRequest,
) -> RepairPlan:
    """Create at most one repair child after the original task exhausts retries.

    Only INVALID_OUTPUT/test failures qualify. Quota, configuration, permission,
    refusal and unknown failures must pause/escalate, never create retry loops.
    Repair tasks require fresh repository reconnaissance before they can run.
    """
    validate_snapshot(snapshot)
    if not isinstance(request, RepairRequest):
        raise ValueError("A structured repair request is required")
    original = next((task for task in snapshot.tasks if task.task_id == original_task_id), None)
    if original is None:
        raise ValueError("Original task does not exist")
    if original.repair_of is not None:
        return RepairPlan(snapshot, None, False, "Recursive repair tasks are disabled")
    if original.status is not TaskStatus.FAILED or original.attempts < original.max_attempts:
        return RepairPlan(snapshot, None, False, "Original task has not exhausted its retry budget")
    if request.failure_kind != "invalid_output":
        return RepairPlan(snapshot, None, False, "Failure category is not eligible for repair planning")
    if not isinstance(request.failed_check, str) or not _CHECK_NAME.fullmatch(request.failed_check):
        raise ValueError("A safe, bounded failing check name is required")
    if (
        not isinstance(request.affected_paths, tuple)
        or not request.affected_paths
        or any(not isinstance(path, str) or not path.strip() for path in request.affected_paths)
        or len(set(request.affected_paths)) != len(request.affected_paths)
    ):
        raise ValueError("Repair request must name unique non-empty affected paths")
    original_paths = {
        path for item in original.work_items for path in item.paths
    }
    if any(path not in original_paths for path in request.affected_paths):
        raise ValueError("Repair paths must be within the original task allowlist")

    # One repair child per original task. A failed child is escalated to a human.
    existing = next((task for task in snapshot.tasks if task.repair_of == original_task_id), None)
    if existing is not None:
        return RepairPlan(snapshot, existing.task_id, False, "Repair task already exists")

    identity = "|".join((
        original_task_id, request.failure_kind, request.failed_check,
        *sorted(request.affected_paths),
    ))
    suffix = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
    repair_id = f"repair-{suffix}"
    if any(task.task_id == repair_id for task in snapshot.tasks):
        return RepairPlan(snapshot, repair_id, False, "Repair task already exists")

    criteria = tuple(original.acceptance_criteria) + (
        f"Previously failing check passes on the new PR head: {request.failed_check}",
        "Independent evidence review approves the exact new PR head",
    )
    item = WorkItem(
        item_id="repair-1",
        title=f"Repair failed check: {request.failed_check}",
        paths=tuple(sorted(request.affected_paths)),
        acceptance_criteria=criteria,
    )
    repair = Task(
        task_id=repair_id,
        repository=original.repository,
        title=f"Repair failed check for {original.task_id}",
        priority=original.priority,
        work_items=(item,),
        acceptance_criteria=criteria,
        dependencies=original.dependencies,
        status=TaskStatus.QUEUED,
        owner=None,
        attempts=0,
        max_attempts=2,
        checkpoint="",
        last_error="",
        reconnaissance_sha="",
        repair_of=original.task_id,
        role=Role.TESTING_RECOVERY.value,
    )
    validate_task(repair)
    updated = LedgerSnapshot(snapshot.tasks + (repair,), snapshot.claims)
    validate_snapshot(updated)
    return RepairPlan(updated, repair_id, True, "Created one bounded repair task; fresh reconnaissance required")
