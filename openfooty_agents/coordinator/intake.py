"""Validated, idempotent task intake for the durable coordinator ledger."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json

from openfooty_agents.coordinator.ledger import LedgerSnapshot, mutate_snapshot
from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem, split_task, validate_task
from openfooty_agents.contracts.role_contract import is_review_only_repository
from openfooty_agents.policies.access_policy import (
    ACTIONS_PROFILE,
    APP_PROFILE,
    ENGINE_PROFILE,
    SANDBOX_PROFILE,
    MAX_TARGETS,
    RepositoryAccessProfile,
    safe_relative,
)


_PROFILES = {
    APP_PROFILE.repository: APP_PROFILE,
    ENGINE_PROFILE.repository: ENGINE_PROFILE,
    SANDBOX_PROFILE.repository: SANDBOX_PROFILE,
    ACTIONS_PROFILE.repository: ACTIONS_PROFILE,
}


@dataclass(frozen=True)
class TaskIntakeResult:
    task_ids: tuple[str, ...]
    created: bool
    split_count: int



def _created_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _same_definition(existing: Task, proposed: Task) -> bool:
    """Compare every intake-controlled field; the stamp is generated per parse."""
    return replace(existing, created_at="") == replace(proposed, created_at="")


def parse_task_definition(raw: str) -> Task:
    """Parse a strict, untrusted JSON task definition into a fresh queued task."""
    if not isinstance(raw, str) or not raw.strip() or len(raw.encode("utf-8")) > 65_536:
        raise ValueError("Task definition must be non-empty and at most 64 KiB")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError("Task definition must be valid JSON") from None
    required = {"task_id", "repository", "title", "priority", "work_items", "acceptance_criteria"}
    optional = {"dependencies", "max_attempts", "role"}
    if not isinstance(payload, dict) or not required.issubset(payload) or set(payload) - required - optional:
        raise ValueError("Task definition has missing or unsupported fields")
    if any(not isinstance(payload[key], str) or not payload[key].strip() for key in ("task_id", "repository", "title")):
        raise ValueError("Task identity, repository and title must be non-empty strings")
    if not isinstance(payload["work_items"], list) or not payload["work_items"]:
        raise ValueError("Task definition requires a non-empty work_items array")
    work_items = []
    for item in payload["work_items"]:
        if not isinstance(item, dict) or set(item) != {
            "item_id", "title", "paths", "acceptance_criteria",
        }:
            raise ValueError("Every work item must use the strict work-item schema")
        if any(not isinstance(item[key], str) or not item[key].strip() for key in ("item_id", "title")):
            raise ValueError("Work-item identity and title must be non-empty strings")
        paths = item["paths"]
        criteria = item["acceptance_criteria"]
        if (
            not isinstance(paths, list) or not paths
            or any(not isinstance(value, str) or not value.strip() for value in paths)
            or not isinstance(criteria, list) or not criteria
            or any(not isinstance(value, str) or not value.strip() for value in criteria)
        ):
            raise ValueError("Work-item paths and acceptance criteria must be non-empty string arrays")
        work_items.append(WorkItem(
            item_id=item["item_id"],
            title=item["title"],
            paths=tuple(paths),
            acceptance_criteria=tuple(criteria),
        ))
    criteria = payload["acceptance_criteria"]
    dependencies = payload.get("dependencies", [])
    if (
        not isinstance(criteria, list) or not criteria
        or any(not isinstance(value, str) or not value.strip() for value in criteria)
        or not isinstance(dependencies, list)
        or any(not isinstance(value, str) or not value.strip() for value in dependencies)
    ):
        raise ValueError("Task criteria and dependencies must be valid arrays")
    task = Task(
        task_id=payload["task_id"],
        repository=payload["repository"],
        title=payload["title"],
        priority=payload["priority"],
        work_items=tuple(work_items),
        acceptance_criteria=tuple(criteria),
        dependencies=tuple(dependencies),
        max_attempts=payload.get("max_attempts", 3),
        role=payload.get("role", "engineering"),
        created_at=_created_now(),
    )
    _validate_new_task(task)
    return task


def _validate_new_task(task: Task) -> None:
    validate_task(task)
    if is_review_only_repository(task.repository):
        raise ValueError("Review-only repositories cannot accept tasks")
    if task.status is not TaskStatus.QUEUED:
        raise ValueError("New tasks must enter the ledger in queued state")
    if (
        task.owner is not None
        or task.attempts != 0
        or task.checkpoint
        or task.last_error
        or task.reconnaissance_sha
        or task.reconnaissance_base_sha
        or task.attempt_history
    ):
        raise ValueError("New tasks cannot carry execution, checkpoint, or stale scan state")
    profile = _PROFILES.get(task.repository)
    if profile is None:
        # Future repositories are eligible through ALLOWED_ORGANIZATIONS. Intake
        # applies the generic blocked-path rules; the owner-reviewed runtime
        # policy still enforces the repository's exact allowed_paths at execution.
        profile = RepositoryAccessProfile(
            key=task.repository, repository=task.repository,
            owner_signoff_paths=frozenset(), allowed_cloud_agent_paths=frozenset(),
        )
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
    chunk duplicates fail closed. CAS conflicts reload and revalidate the full
    task identity before a bounded retry.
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

    def enqueue(snapshot: LedgerSnapshot):
        existing = {item.task_id: item for item in snapshot.tasks}
        present = tuple(task_id for task_id in task_ids if task_id in existing)
        if present:
            if len(present) == len(task_ids) and all(
                _same_definition(existing[chunk.task_id], chunk) for chunk in chunks
            ):
                return snapshot, TaskIntakeResult(task_ids, False, len(chunks))
            raise ValueError("Task ID already exists with different content or lifecycle state")
        updated = LedgerSnapshot(snapshot.tasks + chunks, snapshot.claims)
        return updated, TaskIntakeResult(task_ids, True, len(chunks))

    _, result, _ = mutate_snapshot(store, enqueue, max_attempts=8)
    return result
