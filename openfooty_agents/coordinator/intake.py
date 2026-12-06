"""Validated, idempotent task intake for the durable coordinator ledger."""
from __future__ import annotations

from dataclasses import dataclass

from openfooty_agents.coordinator.ledger import LedgerSnapshot, validate_snapshot
from openfooty_agents.coordinator.scheduler import Task, TaskStatus, split_task, validate_task
from openfooty_agents.policies.access_policy import (
    APP_PROFILE,
    ENGINE_PROFILE,
    MAX_TARGETS,
    safe_relative,
)


_PROFILES = {
    APP_PROFILE.repository: APP_PROFILE,
    ENGINE_PROFILE.repository: ENGINE_PROFILE,
}


@dataclass(frozen=True)
class TaskIntakeResult:
    task_ids: tuple[str, ...]
    created: bool
    split_count: int


def _validate_new_task(task: Task) -> None:
    validate_task(task)
    if task.status is not TaskStatus.QUEUED:
        raise ValueError("New tasks must enter the ledger in queued state")
    if (
        task.owner is not None
        or task.attempts != 0
        or task.checkpoint
        or task.last_error
        or task.reconnaissance_sha
        or task.reconnaissance_base_sha
    ):
        raise ValueError("New tasks cannot carry execution, checkpoint, or stale scan state")
    profile = _PROFILES.get(task.repository)
    if profile is None:
        raise ValueError("No task intake access profile exists for this repository")
    paths = tuple(path for item in task.work_items for path in item.paths)
    if len(paths) > MAX_TARGETS:
        raise ValueError("Task path scope exceeds the intake limit")
    if not all(safe_relative(path, profile) for path in paths):
        raise ValueError("Task contains a path outside the repository access policy")


def enqueue_task(
    store,
    task: Task,
    *,
    max_items_per_task: int = 2,
) -> TaskIntakeResult:
    """Validate, split into small chunks, and persist tasks with one CAS write.

    The intake boundary never accepts reconnaissance evidence; the coordinator
    must create a fresh repository/commit-bound scan immediately before dispatch.
    Existing identical queued tasks are idempotent. Conflicting IDs or partial
    chunk duplicates fail closed. CAS conflicts propagate without blind retry.
    """
    _validate_new_task(task)
    if (
        isinstance(max_items_per_task, bool)
        or not isinstance(max_items_per_task, int)
        or not 1 <= max_items_per_task <= 5
    ):
        raise ValueError("max_items_per_task must be between 1 and 5")

    chunks = split_task(task, max_items=max_items_per_task)
    for chunk in chunks:
        _validate_new_task(chunk)
    task_ids = tuple(chunk.task_id for chunk in chunks)
    if len(task_ids) != len(set(task_ids)):
        raise ValueError("Task splitting produced duplicate task IDs")

    version = store.load()
    existing = {item.task_id: item for item in version.snapshot.tasks}
    present = tuple(task_id for task_id in task_ids if task_id in existing)
    if present:
        if len(present) == len(task_ids) and all(
            existing[chunk.task_id] == chunk for chunk in chunks
        ):
            return TaskIntakeResult(task_ids, False, len(chunks))
        raise ValueError("Task ID already exists with different content or lifecycle state")

    updated = LedgerSnapshot(version.snapshot.tasks + chunks, version.snapshot.claims)
    validate_snapshot(updated)
    store.save(updated, expected_blob_sha=version.blob_sha)
    return TaskIntakeResult(task_ids, True, len(chunks))
