"""Serializable task ledger with leases, checkpoints and stale-claim recovery."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import json
from typing import Callable, TypeVar


class LedgerStoreError(RuntimeError):
    """Base class for durable ledger storage failures."""


class LedgerConflictError(LedgerStoreError):
    """A compare-and-swap write lost to another ledger writer."""


class LedgerAccessError(LedgerStoreError):
    """The ledger backend rejected authentication or permissions."""


class LedgerTransportError(LedgerStoreError):
    """The ledger backend could not be reached or returned invalid data."""


_T = TypeVar("_T")

from openfooty_agents.coordinator.failures import LEASE_EXPIRED, validate_failure_class
from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem, validate_task
from openfooty_agents.policies.repository_registry import snapshot_for


@dataclass(frozen=True)
class TaskClaim:
    task_id: str
    owner: str
    claimed_at: str
    expires_at: str
    # The registry decision in force when the lease was taken. A later edit to
    # config/repositories.json cannot widen a claim that is already running.
    access: dict[str, str] | None = None


@dataclass(frozen=True)
class LedgerSnapshot:
    tasks: tuple[Task, ...]
    claims: tuple[TaskClaim, ...] = ()


def _aware(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Ledger timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _parse_timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError("Ledger timestamp is missing")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Ledger timestamp is invalid") from exc
    return _aware(parsed)


def validate_snapshot(snapshot: LedgerSnapshot) -> None:
    ids = [task.task_id for task in snapshot.tasks]
    if len(ids) != len(set(ids)):
        raise ValueError("Task IDs must be unique in the ledger")
    by_id = {task.task_id: task for task in snapshot.tasks}
    for task in snapshot.tasks:
        validate_task(task)
    claimed_ids = []
    claim_by_id = {claim.task_id: claim for claim in snapshot.claims}
    for task in snapshot.tasks:
        if task.status is TaskStatus.RUNNING and task.task_id not in claim_by_id:
            raise ValueError("Every running task must have a durable claim lease")
    for claim in snapshot.claims:
        if claim.task_id not in by_id or not isinstance(claim.owner, str) or not claim.owner.strip():
            raise ValueError("Claim must reference an existing task and owner")
        if by_id[claim.task_id].status is not TaskStatus.RUNNING:
            raise ValueError("Only running tasks may have active claims")
        if by_id[claim.task_id].owner != claim.owner:
            raise ValueError("Claim owner does not match task owner")
        claimed_at = _parse_timestamp(claim.claimed_at)
        expires_at = _parse_timestamp(claim.expires_at)
        if expires_at <= claimed_at:
            raise ValueError("Claim expiry must be later than claim creation")
        claimed_ids.append(claim.task_id)
    if len(claimed_ids) != len(set(claimed_ids)):
        raise ValueError("A task cannot have multiple simultaneous claims")


def mutate_snapshot(
    store,
    mutation: Callable[[LedgerSnapshot], tuple[LedgerSnapshot, _T]],
    *,
    max_attempts: int = 8,
):
    """Apply a pure, revalidated ledger mutation with bounded CAS conflict retries.

    The mutation is re-run against the latest snapshot after every conflict. It
    must contain no external side effects and must re-check task state, leases,
    dependencies and path locks on every invocation.
    """
    if not callable(mutation):
        raise TypeError("A pure ledger mutation callback is required")
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError("Ledger mutation retry count must be a positive integer")
    for attempt in range(max_attempts):
        version = store.load()
        result = mutation(version.snapshot)
        if not isinstance(result, tuple) or len(result) != 2:
            raise TypeError("Ledger mutation must return (snapshot, result)")
        updated, value = result
        if not isinstance(updated, LedgerSnapshot):
            raise TypeError("Ledger mutation must return a LedgerSnapshot")
        validate_snapshot(updated)
        if updated == version.snapshot:
            return version, value, False
        try:
            saved = store.save(updated, expected_blob_sha=version.blob_sha)
        except LedgerConflictError:
            if attempt + 1 >= max_attempts:
                raise
            continue
        return saved, value, True
    raise LedgerConflictError("Ledger mutation retry budget exhausted")


def recover_expired_claims(snapshot: LedgerSnapshot, now: datetime) -> LedgerSnapshot:
    validate_snapshot(snapshot)
    current = _aware(now)
    tasks = {task.task_id: task for task in snapshot.tasks}
    active_claims = []
    for claim in snapshot.claims:
        if _parse_timestamp(claim.expires_at) > current:
            active_claims.append(claim)
            continue
        task = tasks[claim.task_id]
        attempts = task.attempts + 1
        status = TaskStatus.QUEUED if attempts < task.max_attempts else TaskStatus.FAILED
        tasks[task.task_id] = replace(
            task, status=status, owner=None, attempts=attempts,
            last_error="Task claim lease expired before a terminal result",
            failure_class=LEASE_EXPIRED,
            attempt_history=task.attempt_history + (f"attempt={attempts};failure={LEASE_EXPIRED}",),
        )
    updated = LedgerSnapshot(
        tasks=tuple(tasks[task.task_id] for task in snapshot.tasks),
        claims=tuple(active_claims),
    )
    validate_snapshot(updated)
    return updated


def claim_task(
    snapshot: LedgerSnapshot,
    task_id: str,
    owner: str,
    now: datetime,
    lease_seconds: int = 900,
) -> LedgerSnapshot:
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("A non-empty task owner is required")
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds < 1:
        raise ValueError("Lease duration must be a positive integer")
    current = _aware(now)
    recovered = recover_expired_claims(snapshot, current)
    tasks = {task.task_id: task for task in recovered.tasks}
    task = tasks.get(task_id)
    if task is None:
        raise ValueError("Task does not exist")
    if task.status is not TaskStatus.QUEUED:
        raise ValueError("Only queued tasks can be claimed")
    target_paths = {
        path for item in task.work_items for path in item.paths
    }
    active_paths = {
        path
        for other in recovered.tasks
        if other.repository == task.repository and other.status is TaskStatus.RUNNING
        for item in other.work_items for path in item.paths
    }
    if target_paths & active_paths:
        raise ValueError("Task paths conflict with an active claim in the same repository")
    claim = TaskClaim(
        task_id=task_id,
        owner=owner.strip(),
        claimed_at=current.isoformat(),
        expires_at=(current + timedelta(seconds=lease_seconds)).isoformat(),
        access=snapshot_for(task.repository),
    )
    tasks[task_id] = replace(task, status=TaskStatus.RUNNING, owner=owner.strip())
    updated = LedgerSnapshot(
        tasks=tuple(tasks[item.task_id] for item in recovered.tasks),
        claims=recovered.claims + (claim,),
    )
    validate_snapshot(updated)
    return updated



def renew_claim(
    snapshot: LedgerSnapshot,
    task_id: str,
    owner: str,
    now: datetime,
    lease_seconds: int = 900,
) -> LedgerSnapshot:
    """Extend a live claim lease without changing its owner or creation time.

    A heartbeat arriving at or after expiry is rejected; it cannot resurrect a
    stale lease. The caller must persist the returned snapshot with CAS and
    reload/reconcile any conflict rather than blindly retrying.
    """
    validate_snapshot(snapshot)
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds < 1:
        raise ValueError("Lease duration must be a positive integer")
    current = _aware(now)
    found = False
    claims = []
    for claim in snapshot.claims:
        if claim.task_id != task_id:
            claims.append(claim)
            continue
        found = True
        if claim.owner != owner or _parse_timestamp(claim.expires_at) <= current:
            raise ValueError("A current, unexpired claim by this owner is required")
        claims.append(replace(claim, expires_at=(current + timedelta(seconds=lease_seconds)).isoformat()))
    if not found:
        raise ValueError("A current, unexpired claim by this owner is required")
    updated = LedgerSnapshot(snapshot.tasks, tuple(claims))
    validate_snapshot(updated)
    return updated


def checkpoint_claim(
    snapshot: LedgerSnapshot,
    task_id: str,
    owner: str,
    checkpoint: str,
    now: datetime,
) -> LedgerSnapshot:
    validate_snapshot(snapshot)
    current = _aware(now)
    claim = next((item for item in snapshot.claims if item.task_id == task_id), None)
    if claim is None or claim.owner != owner or _parse_timestamp(claim.expires_at) <= current:
        raise ValueError("A current, unexpired claim by this owner is required")
    if not isinstance(checkpoint, str) or not checkpoint.strip():
        raise ValueError("A non-empty verified checkpoint is required")
    from openfooty_agents.coordinator.review import decode_review_checkpoint

    try:
        published_pull_request = decode_review_checkpoint(checkpoint).pull_request
    except Exception:  # noqa: BLE001 - an unreadable checkpoint names no pull request
        published_pull_request = None
    tasks = {
        task.task_id: (
            replace(task, checkpoint=checkpoint[:1000], pull_request=published_pull_request)
            if task.task_id == task_id else task
        )
        for task in snapshot.tasks
    }
    updated = LedgerSnapshot(tuple(tasks[task.task_id] for task in snapshot.tasks), snapshot.claims)
    validate_snapshot(updated)
    return updated


def finish_task(
    snapshot: LedgerSnapshot,
    task_id: str,
    owner: str,
    now: datetime,
    success: bool,
    error: str = "",
    failure_class: str = "",
) -> LedgerSnapshot:
    validate_snapshot(snapshot)
    current = _aware(now)
    claim = next((item for item in snapshot.claims if item.task_id == task_id), None)
    if claim is None or claim.owner != owner or _parse_timestamp(claim.expires_at) <= current:
        raise ValueError("A current, unexpired claim by this owner is required")
    tasks = {
        task.task_id: (
            replace(
                task,
                status=TaskStatus.COMPLETED if success else TaskStatus.FAILED,
                owner=None,
                last_error="" if success else (error[:1000] or "Task failed"),
                failure_class="" if success else validate_failure_class(failure_class),
            )
            if task.task_id == task_id else task
        )
        for task in snapshot.tasks
    }
    updated = LedgerSnapshot(
        tuple(tasks[task.task_id] for task in snapshot.tasks),
        tuple(item for item in snapshot.claims if item.task_id != task_id),
    )
    validate_snapshot(updated)
    return updated


def encode_snapshot(snapshot: LedgerSnapshot) -> str:
    validate_snapshot(snapshot)
    tasks = []
    for task in snapshot.tasks:
        item = asdict(task)
        item["status"] = task.status.value
        tasks.append(item)
    payload = {
        "version": 1,
        "tasks": tasks,
        "claims": [asdict(claim) for claim in snapshot.claims],
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def decode_snapshot(raw: str) -> LedgerSnapshot:
    try:
        payload = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Ledger JSON is invalid") from exc
    if (
        not isinstance(payload, dict)
        or isinstance(payload.get("version"), bool)
        or payload.get("version") != 1
    ):
        raise ValueError("Unsupported ledger format version")
    try:
        tasks = []
        for item in payload["tasks"]:
            work_items = tuple(
                WorkItem(
                    item_id=work["item_id"],
                    title=work["title"],
                    paths=tuple(work["paths"]),
                    acceptance_criteria=tuple(work["acceptance_criteria"]),
                )
                for work in item["work_items"]
            )
            tasks.append(Task(
                task_id=item["task_id"],
                repository=item["repository"],
                title=item["title"],
                priority=item["priority"],
                work_items=work_items,
                acceptance_criteria=tuple(item["acceptance_criteria"]),
                dependencies=tuple(item.get("dependencies", ())),
                status=TaskStatus(item["status"]),
                owner=item.get("owner"),
                attempts=item.get("attempts", 0),
                max_attempts=item.get("max_attempts", 3),
                checkpoint=item.get("checkpoint", ""),
                pull_request=item.get("pull_request"),
                last_error=item.get("last_error", ""),
                reconnaissance_sha=item.get("reconnaissance_sha", ""),
                reconnaissance_base_sha=item.get("reconnaissance_base_sha", ""),
                repair_of=item.get("repair_of"),
                role=item.get("role", "engineering"),
                attempt_history=tuple(item.get("attempt_history", ())),
                repair_pull_request=item.get("repair_pull_request"),
                repair_branch=item.get("repair_branch", ""),
                repair_head_sha=item.get("repair_head_sha", ""),
                repair_pr_base_sha=item.get("repair_pr_base_sha", ""),
                created_at=item.get("created_at", ""),
                failure_class=item.get("failure_class", ""),
            ))
        claims = tuple(TaskClaim(**claim) for claim in payload["claims"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Ledger structure is invalid") from exc
    snapshot = LedgerSnapshot(tuple(tasks), claims)
    validate_snapshot(snapshot)
    return snapshot
