"""Single-task dispatcher core; provider execution is injected by the runtime.

This module deliberately does not choose a provider or make network requests.
It coordinates one bounded task using the durable CAS ledger. Production callers
must serialize this operation with the documented GitHub Actions concurrency group.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from threading import Event, Lock, Thread
from typing import Callable

from openfooty_agents.recovery.repair_planner import RepairRequest, enqueue_repair_task
from openfooty_agents.coordinator.completion import (
    CompletionEvidence,
    completion_evidence_errors,
)
from openfooty_agents.coordinator.ledger import (
    LedgerSnapshot,
    claim_task,
    finish_task,
    recover_expired_claims,
    renew_claim,
    validate_snapshot,
)
from openfooty_agents.coordinator.scheduler import (
    Task,
    TaskStatus,
    apply_failure,
    select_ready_tasks,
)
from openfooty_agents.providers.routing import FailureKind
from openfooty_agents.coordinator.review import decode_review_checkpoint


@dataclass(frozen=True)
class ExecutionOutcome:
    success: bool
    failure_kind: FailureKind | str | None = None
    message: str = ""
    completion: CompletionEvidence | None = None
    repair_request: RepairRequest | None = None
    awaiting_review: bool = False
    checkpoint: str = ""


@dataclass(frozen=True)
class DispatchResult:
    status: str
    task_id: str | None = None
    owner: str | None = None
    detail: str = ""


Executor = Callable[[Task], ExecutionOutcome]


# Only fixed, coordinator-authored diagnostics may be persisted. Arbitrary
# executor messages can contain provider payloads, credentials, or task data.
_SAFE_EXECUTOR_DIAGNOSTICS = frozenset({
    "Model proposal did not satisfy the strict patch contract",
    "Model proposal rejected by patch contract: Model response is empty",
    "Model proposal rejected by patch contract: Model response must be one JSON object",
    "Model proposal rejected by patch contract: Proposal must contain exactly summary, patch and tests",
    "Model proposal rejected by patch contract: Proposal summary is invalid",
    "Model proposal rejected by patch contract: A unified diff is required",
    "Model proposal rejected by patch contract: Patch exceeds the size limit",
    "Model proposal rejected by patch contract: Binary and symlink changes are not accepted",
    "Model proposal rejected by patch contract: Tests must be a list of non-empty descriptions",
    "Model proposal rejected by patch contract: Task path allowlist is invalid",
    "Model proposal rejected by patch contract: Patch contains no standard unified diff file headers",
    "Model proposal rejected by patch contract: Every file diff must have exactly one old/new path marker pair",
    "Model proposal rejected by patch contract: File deletion proposals are not accepted",
    "Model proposal rejected by patch contract: Diff path markers do not match the declared file path",
    "Model proposal rejected by patch contract: Renames and cross-path changes are not accepted",
    "Model proposal rejected by patch contract: Patch touches a path outside the task allowlist",
    "Model proposal rejected by patch contract: Duplicate or ambiguous file headers are not accepted",
    "Isolated patch validation or trusted tests did not pass",
    "A separate target-repository publisher token is required",
    "No reviewed execution policy exists for the target repository",
    "Task paths failed the target repository access policy",
    "Mandatory repository reconnaissance report is missing",
    "Target main branch moved after reconnaissance; retry with a fresh scan",
    "The selected agent seat is not configured for code-patch work",
    "Validated patch produced a non-regular file",
    "Owner-controlled runtime policy is missing or invalid",
    "Target repository checkout failed; operator diagnosis may be required",
    "PR publication failed; no task completion was recorded",
})


def _safe_failure_detail(failure: FailureKind, message: str) -> str:
    """Retain useful fixed diagnostics without persisting arbitrary model/error text."""
    if isinstance(message, str) and message in _SAFE_EXECUTOR_DIAGNOSTICS:
        return message
    if (
        isinstance(message, str)
        and message.startswith("Production executor failed (")
        and message.endswith("); operator diagnosis required")
    ):
        exception_name = message[len("Production executor failed ("):-len("); operator diagnosis required")]
        if exception_name.isidentifier():
            return message
    if (
        isinstance(message, str)
        and message.startswith("Executor raised ")
        and message.endswith("; operator diagnosis required")
    ):
        exception_name = message[len("Executor raised "):-len("; operator diagnosis required")]
        if exception_name.isidentifier():
            return message
    return f"Executor failed ({failure.value})"


def _save(store, snapshot: LedgerSnapshot, blob_sha: str):
    """Persist once; callers must reconcile a CAS conflict instead of blind retry."""
    return store.save(snapshot, expected_blob_sha=blob_sha)



class LeaseHeartbeatExecutor:
    """Wrap an executor with a CAS-backed background lease heartbeat.

    The wrapper runs inside dispatch_once after the initial claim is persisted.
    It stops and joins the heartbeat thread before returning, so task settlement
    cannot race an in-flight heartbeat write. Any heartbeat error invalidates
    the executor's result; callers must not mark the task complete.
    """

    def __init__(
        self,
        store,
        executor: Executor,
        *,
        owner: str,
        lease_seconds: int = 900,
        heartbeat_interval_seconds: int = 300,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not callable(executor):
            raise TypeError("A callable task executor is required")
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("A non-empty heartbeat owner is required")
        if (
            isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int)
            or lease_seconds < 2
        ):
            raise ValueError("Lease duration must be at least two seconds")
        if (
            isinstance(heartbeat_interval_seconds, bool)
            or not isinstance(heartbeat_interval_seconds, int)
            or heartbeat_interval_seconds < 1
            or heartbeat_interval_seconds >= lease_seconds
        ):
            raise ValueError("Heartbeat interval must be positive and shorter than the lease")
        self.store = store
        self.executor = executor
        self.owner = owner.strip()
        self.lease_seconds = lease_seconds
        self.interval = heartbeat_interval_seconds
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def __call__(self, task: Task) -> ExecutionOutcome:
        stop = Event()
        write_lock = Lock()
        heartbeat_error: list[str] = []

        def beat() -> None:
            while not stop.wait(self.interval):
                try:
                    with write_lock:
                        version = self.store.load()
                        renewed = renew_claim(
                            version.snapshot, task.task_id, self.owner,
                            self.clock(), self.lease_seconds,
                        )
                        self.store.save(renewed, expected_blob_sha=version.blob_sha)
                except Exception as exc:  # noqa: BLE001 - retain only exception type
                    heartbeat_error.append(type(exc).__name__)
                    stop.set()
                    return

        thread = Thread(target=beat, name="openfooty-lease-heartbeat", daemon=True)
        thread.start()
        try:
            outcome = self.executor(task)
        finally:
            stop.set()
            thread.join()
        if heartbeat_error:
            return ExecutionOutcome(
                False, FailureKind.UNKNOWN,
                "Lease heartbeat failed; executor result was not accepted",
            )
        return outcome


def dispatch_once(
    store,
    executor: Executor,
    *,
    owner: str,
    now: datetime,
    lease_seconds: int = 900,
    clock: Callable[[], datetime] | None = None,
    heartbeat_interval_seconds: int | None = None,
) -> DispatchResult:
    """Recover stale claims, claim one ready task, execute it, and persist its result.

    Tasks without reconnaissance evidence are intentionally not dispatchable.
    Provider calls are supplied by an injected executor and are not implemented
    by this module. Exceptions are classified without persisting exception text,
    which could contain credentials or other sensitive request data.
    """
    if not callable(executor):
        raise TypeError("A callable task executor is required")
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds < 2:
        raise ValueError("Lease duration must be at least two seconds for safe heartbeats")
    heartbeat_interval = heartbeat_interval_seconds
    if heartbeat_interval is None:
        heartbeat_interval = max(1, min(300, lease_seconds // 3))
    version = store.load()
    snapshot = version.snapshot

    recovered = recover_expired_claims(snapshot, now)
    if recovered != snapshot:
        version = _save(store, recovered, version.blob_sha)
        snapshot = recovered

    completed = {
        task.task_id for task in snapshot.tasks
        if task.status is TaskStatus.COMPLETED
    }
    ready_candidates = select_ready_tasks(
        snapshot.tasks,
        completed_ids=completed,
        max_concurrent=1,
    )
    # Keep running-task path locks in the scheduler input, then fail closed if
    # the highest-priority ready task has not completed commit-bound scanning.
    ready = tuple(
        task for task in ready_candidates
        if task.reconnaissance_sha and task.reconnaissance_base_sha
    )
    if not ready:
        return DispatchResult("idle", detail="No queued task has satisfied dependencies and reconnaissance")
    task = ready[0]

    claimed = claim_task(snapshot, task.task_id, owner, now, lease_seconds)
    version = _save(store, claimed, version.blob_sha)
    claimed_task = next(item for item in claimed.tasks if item.task_id == task.task_id)

    try:
        heartbeat_executor = LeaseHeartbeatExecutor(
            store, executor, owner=owner, lease_seconds=lease_seconds,
            heartbeat_interval_seconds=heartbeat_interval, clock=clock,
        )
        outcome = heartbeat_executor(claimed_task)
        if not isinstance(outcome, ExecutionOutcome) or not isinstance(outcome.success, bool):
            outcome = ExecutionOutcome(False, FailureKind.INVALID_OUTPUT, "Executor returned an invalid outcome")
        elif outcome.awaiting_review:
            try:
                decode_review_checkpoint(outcome.checkpoint)
                if outcome.success:
                    raise ValueError("Review-wait outcome cannot also claim success")
            except ValueError:
                outcome = ExecutionOutcome(False, FailureKind.INVALID_OUTPUT, "Review checkpoint failed validation")
        elif outcome.success and completion_evidence_errors(outcome.completion):
            outcome = ExecutionOutcome(False, FailureKind.INVALID_OUTPUT, "Completion evidence failed verification")
    except Exception as exc:  # noqa: BLE001 - convert safely; never persist exception text
        outcome = ExecutionOutcome(
            False,
            FailureKind.UNKNOWN,
            f"Executor raised {type(exc).__name__}; operator diagnosis required",
        )

    # Reload before settlement so a concurrent/expired lease is never overwritten.
    latest = store.load()
    current_claim = next(
        (claim for claim in latest.snapshot.claims if claim.task_id == task.task_id),
        None,
    )
    if current_claim is None or current_claim.owner != owner:
        return DispatchResult(
            "lease_lost", task.task_id, owner,
            "Execution ended but the durable claim is no longer owned by this worker",
        )

    finished_at = (clock or (lambda: datetime.now(timezone.utc)))()
    if outcome.awaiting_review:
        try:
            released = finish_task(
                latest.snapshot, task.task_id, owner, finished_at, success=False,
                error="Awaiting independent review and exact-head checks",
            )
        except ValueError:
            return DispatchResult("lease_lost", task.task_id, owner,
                "Execution ended after the durable lease expired; review checkpoint was not saved")
        tasks = {item.task_id: item for item in released.tasks}
        tasks[task.task_id] = replace(
            tasks[task.task_id], status=TaskStatus.AWAITING_REVIEW,
            checkpoint=outcome.checkpoint, last_error="", owner=None,
        )
        settled = LedgerSnapshot(
            tasks=tuple(tasks[item.task_id] for item in released.tasks), claims=released.claims,
        )
        validate_snapshot(settled)
        status = TaskStatus.AWAITING_REVIEW.value
    elif outcome.success:
        try:
            settled = finish_task(
                latest.snapshot, task.task_id, owner, finished_at, success=True
            )
        except ValueError:
            return DispatchResult(
                "lease_lost", task.task_id, owner,
                "Execution ended after the durable lease expired; result was not settled",
            )
        status = "completed"
    else:
        try:
            failure = FailureKind(outcome.failure_kind)
        except (TypeError, ValueError):
            failure = FailureKind.UNKNOWN
        safe_detail = _safe_failure_detail(failure, outcome.message)
        try:
            released = finish_task(
                latest.snapshot,
                task.task_id,
                owner,
                finished_at,
                success=False,
                error=safe_detail,
            )
        except ValueError:
            return DispatchResult(
                "lease_lost", task.task_id, owner,
                "Execution ended after the durable lease expired; failure was not settled",
            )
        tasks = {item.task_id: item for item in released.tasks}
        failed_task = apply_failure(
            tasks[task.task_id],
            failure,
            safe_detail,
        )
        tasks[task.task_id] = replace(failed_task, owner=None)
        settled = LedgerSnapshot(
            tasks=tuple(tasks[item.task_id] for item in released.tasks),
            claims=released.claims,
        )
        validate_snapshot(settled)
        status = tasks[task.task_id].status.value
        repair_detail = ""
        if status == TaskStatus.FAILED.value and outcome.repair_request is not None:
            try:
                plan = enqueue_repair_task(settled, task.task_id, outcome.repair_request)
            except (TypeError, ValueError):
                plan = None
                repair_detail = "; malformed repair metadata ignored"
            if plan is not None:
                settled = plan.snapshot
                if plan.created:
                    repair_detail = f"; repair task {plan.repair_task_id} queued for fresh reconnaissance"

    _save(store, settled, latest.blob_sha)
    detail = "Task completed" if outcome.success else (
        "PR published; awaiting exact-head checks and independent review"
        if outcome.awaiting_review else f"Task failed ({failure.value}){repair_detail}"
    )
    return DispatchResult(status, task.task_id, owner, detail)
