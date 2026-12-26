"""Deterministic task scheduling and bounded retry policy."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
import re
from typing import Iterable

from openfooty_agents.contracts.role_contract import Role, TASK_ROLES, is_allowed_repository
from openfooty_agents.coordinator.failures import validate_failure_class
from openfooty_agents.providers.routing import FailureKind

_SCAN_ID = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}$")
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,239}$")
# One band of promotion per window, so old queued work cannot be starved by a
# steady stream of new high-priority tasks.
AGING_WINDOW_SECONDS = 6 * 3600


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_REVIEW = "awaiting_review"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True)
class WorkItem:
    item_id: str
    title: str
    paths: tuple[str, ...]
    acceptance_criteria: tuple[str, ...]


@dataclass(frozen=True)
class Task:
    task_id: str
    repository: str
    title: str
    priority: int
    work_items: tuple[WorkItem, ...]
    acceptance_criteria: tuple[str, ...]
    dependencies: tuple[str, ...] = ()
    status: TaskStatus = TaskStatus.QUEUED
    owner: str | None = None
    attempts: int = 0
    max_attempts: int = 3
    checkpoint: str = ""
    # The pull request this task published, kept beside the checkpoint so a
    # settled task names its change without decoding anything.
    pull_request: int | None = None
    last_error: str = ""
    reconnaissance_sha: str = ""
    reconnaissance_base_sha: str = ""
    repair_of: str | None = None
    role: str = Role.ENGINEERING.value
    attempt_history: tuple[str, ...] = ()
    # Diagnosis category written where the failure is known, so a terminal
    # record does not have to be re-derived by matching error prose.
    failure_class: str = ""
    repair_pull_request: int | None = None
    repair_branch: str = ""
    repair_head_sha: str = ""
    # Immutable PR base for review completion; reconnaissance_base_sha is the PR head used for execution.
    repair_pr_base_sha: str = ""
    # Intake stamps this so the scheduler can age queued work.
    created_at: str = ""


def queued_since(task: Task) -> datetime | None:
    """Return the queued timestamp, or None when the task has no usable one."""
    if not task.created_at:
        return None
    try:
        created = datetime.fromisoformat(task.created_at.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    if created.tzinfo is None or created.utcoffset() is None:
        return None
    return created.astimezone(timezone.utc)


def queued_age_seconds(task: Task, now: datetime | None = None) -> int | None:
    """How long a task has been waiting, or None when it has no timestamp."""
    created = queued_since(task)
    if created is None:
        return None
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("Aging requires a timezone-aware reference time")
    return max(0, int((current.astimezone(timezone.utc) - created).total_seconds()))


def effective_priority(task: Task, now: datetime | None = None) -> int:
    """Promote a long-waiting task one band per aging window.

    A task that waits six hours competes one band higher, twelve hours two
    bands higher, and never above band 1. Tasks without a timestamp keep their
    stated priority, so legacy ledger records behave exactly as before.
    """
    age = queued_age_seconds(task, now)
    if age is None:
        return task.priority
    return max(1, task.priority - age // AGING_WINDOW_SECONDS)


def validate_attempt_budget(attempts: int, max_attempts: int, *, maximum: int = 3) -> bool:
    """Return whether a task has a valid, unexhausted bounded attempt budget."""
    return (
        not isinstance(attempts, bool)
        and isinstance(attempts, int)
        and attempts >= 0
        and not isinstance(max_attempts, bool)
        and isinstance(max_attempts, int)
        and 1 <= max_attempts <= maximum
        and attempts < max_attempts
    )


def validate_task(task: Task) -> None:
    if not task.task_id.strip() or not task.title.strip():
        raise ValueError("Task identity and title are required")
    if not is_allowed_repository(task.repository):
        raise ValueError("Task repository is outside the approved project scope")
    try:
        task_role = Role(task.role)
    except (TypeError, ValueError):
        raise ValueError("Task must be assigned to a defined agent seat") from None
    if task_role not in TASK_ROLES:
        raise ValueError("The independent auditor cannot be assigned ordinary tasks")
    if isinstance(task.priority, bool) or not isinstance(task.priority, int) or task.priority < 1:
        raise ValueError("Priority must be a positive integer (1 is highest)")
    if task.created_at and queued_since(task) is None:
        raise ValueError("Task creation timestamp must be timezone-aware ISO-8601")
    if not task.work_items or not task.acceptance_criteria:
        raise ValueError("Task requires scoped work items and acceptance criteria")
    if (
        isinstance(task.attempts, bool) or not isinstance(task.attempts, int)
        or isinstance(task.max_attempts, bool) or not isinstance(task.max_attempts, int)
        or task.attempts < 0 or task.max_attempts < 1 or task.attempts > task.max_attempts
    ):
        raise ValueError("Task retry counters are invalid")
    if not isinstance(task.status, TaskStatus):
        raise ValueError("Task status must be a valid TaskStatus")
    if task.status is TaskStatus.RUNNING and (
        not _SCAN_ID.fullmatch(task.reconnaissance_sha)
        or not _COMMIT_SHA.fullmatch(task.reconnaissance_base_sha)
    ):
        raise ValueError("A repository reconnaissance scan bound to a commit is required before work can run")
    if task.reconnaissance_sha and not _SCAN_ID.fullmatch(task.reconnaissance_sha):
        raise ValueError("Reconnaissance scan ID must be a full SHA-256 digest")
    if task.reconnaissance_base_sha and not _COMMIT_SHA.fullmatch(task.reconnaissance_base_sha):
        raise ValueError("Reconnaissance base must be a full Git commit SHA")
    if bool(task.reconnaissance_sha) != bool(task.reconnaissance_base_sha):
        raise ValueError("Reconnaissance scan ID and base commit must be stored together")
    if task.owner is not None and (not isinstance(task.owner, str) or not task.owner.strip()):
        raise ValueError("Task owner must be non-empty when assigned")
    if task.pull_request is not None and (
        isinstance(task.pull_request, bool)
        or not isinstance(task.pull_request, int)
        or task.pull_request < 1
    ):
        raise ValueError("Task pull request must be a positive integer when recorded")
    if task.repair_of is not None and (not isinstance(task.repair_of, str) or not task.repair_of.strip() or task.repair_of == task.task_id):
        raise ValueError("Repair task must reference a different, non-empty original task ID")
    if task_role is Role.ENGINEERING2 and task.repair_of is None:
        raise ValueError("Engineering 2 accepts reviewer-repair tasks only")
    repair_metadata = (
        task.repair_pull_request is not None,
        bool(task.repair_branch),
        bool(task.repair_head_sha),
        bool(task.repair_pr_base_sha),
    )
    if any(repair_metadata) and not all(repair_metadata):
        raise ValueError("In-place repair requires the PR number, branch, exact head and tested base")
    if task.repair_pull_request is not None and (
        isinstance(task.repair_pull_request, bool)
        or not isinstance(task.repair_pull_request, int)
        or task.repair_pull_request < 1
        or task_role is not Role.ENGINEERING2
        or task.repair_of is None
    ):
        raise ValueError("In-place PR repair metadata is restricted to Engineering 2 repair tasks")
    if task.repair_branch and (
        not _BRANCH.fullmatch(task.repair_branch)
        or ".." in task.repair_branch
        or "//" in task.repair_branch
        or "@{" in task.repair_branch
        or task.repair_branch.endswith(("/", "."))
    ):
        raise ValueError("In-place repair branch name is invalid")
    if task.repair_head_sha and not _COMMIT_SHA.fullmatch(task.repair_head_sha):
        raise ValueError("In-place repair requires a full reviewed PR head SHA")
    if task.repair_pr_base_sha and not _COMMIT_SHA.fullmatch(task.repair_pr_base_sha):
        raise ValueError("In-place repair requires a full tested PR base SHA")
    if (
        not isinstance(task.attempt_history, tuple)
        or len(task.attempt_history) > 20
        or any(not isinstance(item, str) or not item.strip() or len(item) > 120 for item in task.attempt_history)
    ):
        raise ValueError("Task attempt history is invalid or exceeds its retention bound")
    validate_failure_class(task.failure_class)
    item_ids = [item.item_id for item in task.work_items]
    if len(item_ids) != len(set(item_ids)) or any(not item_id.strip() for item_id in item_ids):
        raise ValueError("Work item IDs must be non-empty and unique")
    all_paths: list[str] = []
    for item in task.work_items:
        if (
            not isinstance(item.title, str) or not item.title.strip()
            or not item.paths or not item.acceptance_criteria
            or any(not isinstance(path, str) or not path.strip() for path in item.paths)
            or any(not isinstance(value, str) or not value.strip() for value in item.acceptance_criteria)
        ):
            raise ValueError("Every work item needs a title, valid paths and acceptance criteria")
        all_paths.extend(item.paths)
    if len(all_paths) != len(set(all_paths)):
        raise ValueError("Task work items cannot claim the same path twice")
    if (
        any(not isinstance(dependency, str) or not dependency.strip() for dependency in task.dependencies)
        or len(task.dependencies) != len(set(task.dependencies))
        or task.task_id in task.dependencies
    ):
        raise ValueError("Task dependencies must be non-empty, unique and cannot include the task itself")


def split_task(task: Task, max_items: int = 2) -> tuple[Task, ...]:
    """Split only at explicitly independent work-item boundaries."""
    validate_task(task)
    if isinstance(max_items, bool) or not isinstance(max_items, int) or max_items < 1:
        raise ValueError("max_items must be a positive integer")
    if len(task.work_items) <= max_items:
        return (task,)
    chunks = []
    for index in range(0, len(task.work_items), max_items):
        sequence = index // max_items + 1
        chunks.append(replace(
            task,
            task_id=f"{task.task_id}-{sequence:02d}",
            title=f"{task.title} (chunk {sequence})",
            work_items=task.work_items[index:index + max_items],
            dependencies=task.dependencies,
            status=TaskStatus.QUEUED,
            owner=None,
            attempts=0,
            checkpoint="",
            last_error="",
            failure_class="",
            attempt_history=(),
        ))
    return tuple(chunks)


def select_ready_tasks(
    tasks: Iterable[Task],
    completed_ids: Iterable[str] = (),
    locked_paths: Iterable[str] = (),
    max_concurrent: int = 1,
    now: datetime | None = None,
) -> tuple[Task, ...]:
    """Select highest-priority non-conflicting queued work with satisfied dependencies.

    Ordering is aged priority first, then oldest queue entry, then task ID, so a
    tie always resolves the same way and long-waiting work moves up.
    """
    if isinstance(max_concurrent, bool) or not isinstance(max_concurrent, int) or max_concurrent < 1:
        raise ValueError("max_concurrent must be a positive integer")
    items = tuple(tasks)
    completed = set(completed_ids)
    reserved = set(locked_paths)
    for task in items:
        if task.status is TaskStatus.RUNNING:
            reserved.update(path for item in task.work_items for path in item.paths)

    ready = [
        task for task in items
        if task.status is TaskStatus.QUEUED
        and set(task.dependencies).issubset(completed)
    ]
    ready.sort(key=lambda task: (
        effective_priority(task, now), task.created_at, task.task_id,
    ))
    selected: list[Task] = []
    for task in ready:
        paths = {path for item in task.work_items for path in item.paths}
        if paths & reserved:
            continue
        selected.append(task)
        reserved.update(paths)
        if len(selected) >= max_concurrent:
            break
    return tuple(selected)


def apply_failure(
    task: Task, failure: FailureKind | str, reason: str = "",
    *, failure_class: str = "",
) -> Task:
    """Retry bounded repairable failures; defer cooldowns without consuming attempts.

    ``failure_class`` overrides the class derived from ``failure`` for terminal
    states the coordinator decides itself (a closed pull request is an
    invalid-output attempt, but the diagnosis is ``pull_request_closed``).
    """
    validate_task(task)
    try:
        kind = FailureKind(failure)
    except (TypeError, ValueError):
        kind = FailureKind.UNKNOWN
    stored_class = validate_failure_class(failure_class) or kind.value

    if kind is FailureKind.COOLDOWN:
        # No provider request was made and no task attempt was consumed, so the
        # record keeps the class of whatever failure it last recorded.
        return replace(
            task, status=TaskStatus.QUEUED, owner=None,
            last_error="A configured provider or GitHub API is temporarily rate limited or cooling down",
        )
    if kind in (FailureKind.TRANSIENT, FailureKind.INVALID_OUTPUT):
        attempts = task.attempts + 1
        status = TaskStatus.FAILED if attempts >= task.max_attempts else TaskStatus.QUEUED
        return replace(
            task, status=status, attempts=attempts,
            last_error=reason[:1000] or kind.value,
            failure_class=stored_class,
            attempt_history=task.attempt_history + (f"attempt={attempts};failure={kind.value}",),
        )
    if kind in (FailureKind.QUOTA_EXHAUSTED, FailureKind.CONFIGURATION,
                FailureKind.PERMISSION, FailureKind.UNKNOWN):
        return replace(
            task, status=TaskStatus.BLOCKED, last_error=reason[:1000] or kind.value,
            failure_class=stored_class,
            attempt_history=task.attempt_history + (f"attempt={task.attempts};failure={kind.value}",),
        )
    return replace(
        task, status=TaskStatus.FAILED, last_error=reason[:1000] or kind.value,
        failure_class=stored_class,
        attempt_history=task.attempt_history + (f"attempt={task.attempts};failure={kind.value}",),
    )


def checkpoint_task(task: Task, checkpoint: str, owner: str | None = None) -> Task:
    validate_task(task)
    if not isinstance(checkpoint, str) or not checkpoint.strip():
        raise ValueError("A non-empty verified checkpoint is required")
    return replace(task, checkpoint=checkpoint[:1000], owner=owner or task.owner)


def attach_reconnaissance(task: Task, scan_id: str, base_sha: str) -> Task:
    """Attach a completed scan and exact repository commit to a queued task."""
    validate_task(task)
    if task.status is not TaskStatus.QUEUED:
        raise ValueError("Reconnaissance can only be attached before a task is claimed")
    if not isinstance(scan_id, str) or not _SCAN_ID.fullmatch(scan_id):
        raise ValueError("A full SHA-256 reconnaissance scan ID is required")
    if not isinstance(base_sha, str) or not _COMMIT_SHA.fullmatch(base_sha):
        raise ValueError("A full Git commit SHA is required for reconnaissance")
    return replace(task, reconnaissance_sha=scan_id, reconnaissance_base_sha=base_sha)
