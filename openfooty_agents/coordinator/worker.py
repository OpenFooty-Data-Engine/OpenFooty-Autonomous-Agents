"""Single-task dispatcher core; provider execution is injected by the runtime.

This module deliberately does not choose a provider or make network requests.
It coordinates one bounded task using the durable CAS ledger. Concurrent workers
may share the ledger only through revalidated bounded CAS mutations and path locks.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from threading import Event, Lock, Thread
from typing import Callable

from openfooty_agents.contracts.role_contract import Role
from openfooty_agents.recovery.repair_planner import RepairRequest, enqueue_repair_task
from openfooty_agents.coordinator.completion import (
    CompletionEvidence,
    completion_evidence_errors,
)
from openfooty_agents.coordinator.ledger import (
    LedgerConflictError,
    LedgerSnapshot,
    claim_task,
    finish_task,
    recover_expired_claims,
    renew_claim,
    validate_snapshot,
    mutate_snapshot,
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
    artifact_kind: str = ""
    artifact_sha256: str = ""


@dataclass(frozen=True)
class DispatchResult:
    status: str
    task_id: str | None = None
    owner: str | None = None
    detail: str = ""


Executor = Callable[[Task], ExecutionOutcome]


def _valid_completion_artifact(outcome: ExecutionOutcome) -> bool:
    """A data-completion task completes on a content-addressed artifact, not a PR."""
    if outcome.completion is not None:
        return False
    if outcome.artifact_kind != "completion_candidates":
        return False
    digest = outcome.artifact_sha256
    return (
        isinstance(digest, str)
        and len(digest) == 64
        and all(character in "0123456789abcdef" for character in digest)
    )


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
    "Patch did not satisfy the deterministic sandbox acceptance criteria after bounded repair attempts",
    "A scoped source file is not a bounded regular text file",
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
    "Reviewed pull request is closed; a repair cannot be published",
    "Data-completion tasks run in the scheduled investigation workflow",
    "Completion artifact failed verification",
    "Completion queue artifact path is not configured",
    "Completion investigation produced no content-addressed candidate artifact",
    "Only the data_completion role may run completion investigation",
})


_SAFE_PATCH_AGENT_CATEGORIES = frozenset({
    "unknown_agent_role",
    "role_not_authorized_for_patch",
    "missing_role_task_profile",
    "unapproved_role_provider_override",
    "missing_role_provider_order",
    "invalid_patch_task_title",
    "invalid_patch_acceptance_criteria",
    "invalid_patch_path_allowlist",
    "patch_source_scope_mismatch",
    "invalid_patch_source_types",
    "patch_source_context_too_large",
    "recon_context_too_large",
    "unapproved_patch_repair_feedback",
    "unclassified_patch_agent_value_error",
})


_TEST_INTEGRITY_PREFIX = "Patch weakens test coverage ("
_TEST_INTEGRITY_CODES = frozenset({
    "test_method_removed", "assertions_reduced",
    "tautological_assertion", "test_skipped",
})


def _is_test_integrity_summary(message: str) -> bool:
    """The summary is a fixed prefix plus a subset of four fixed codes."""
    if not (message.startswith(_TEST_INTEGRITY_PREFIX) and message.endswith(")")):
        return False
    codes = {code.strip() for code in message[len(_TEST_INTEGRITY_PREFIX):-1].split(",")}
    return bool(codes) and codes <= _TEST_INTEGRITY_CODES


def _safe_failure_detail(failure: FailureKind, message: str) -> str:
    """Retain fixed diagnostics and allowlisted categories, never arbitrary text."""
    if isinstance(message, str) and message in _SAFE_EXECUTOR_DIAGNOSTICS:
        return message
    if isinstance(message, str) and _is_test_integrity_summary(message):
        return message
    prefix = "Patch generation rejected a fixed configuration or input contract (category="
    if isinstance(message, str) and message.startswith(prefix) and message.endswith(")"):
        category = message[len(prefix):-1]
        if category in _SAFE_PATCH_AGENT_CATEGORIES:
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
                        def renew(snapshot):
                            updated = renew_claim(
                                snapshot, task.task_id, self.owner,
                                self.clock(), self.lease_seconds,
                            )
                            return updated, None
                        mutate_snapshot(self.store, renew, max_attempts=8)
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
    repair_only: bool = False,
    execution_repositories: tuple[str, ...] | None = None,
) -> DispatchResult:
    """Claim, execute and settle one task using revalidated bounded CAS mutations.

    Every ledger write reloads and reapplies its pure mutation after a conflict.
    Claims are reselected against current running-task path locks, heartbeats
    revalidate lease ownership/expiry, and settlement revalidates the same lease
    before changing task state. A lost lease never settles stale executor output.
    """
    if not callable(executor):
        raise TypeError("A callable task executor is required")
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds < 2:
        raise ValueError("Lease duration must be at least two seconds for safe heartbeats")
    heartbeat_interval = heartbeat_interval_seconds
    if heartbeat_interval is None:
        heartbeat_interval = max(1, min(300, lease_seconds // 3))
    current_clock = clock or (lambda: datetime.now(timezone.utc))
    allowed_repositories = None
    if execution_repositories is not None:
        if (
            not isinstance(execution_repositories, tuple)
            or not execution_repositories
            or any(not isinstance(repo, str) or not repo.strip() for repo in execution_repositories)
            or len(execution_repositories) != len(set(execution_repositories))
        ):
            raise ValueError("Execution repository scope must be a non-empty tuple of unique repository names")
        allowed_repositories = frozenset(execution_repositories)

    def prepare(snapshot: LedgerSnapshot):
        claim_now = current_clock()
        recovered = recover_expired_claims(snapshot, claim_now)
        completed = {
            item.task_id for item in recovered.tasks
            if item.status is TaskStatus.COMPLETED
        }
        selection_pool = tuple(
            item for item in recovered.tasks
            if (item.repair_of is not None) == repair_only
            and (allowed_repositories is None or item.repository in allowed_repositories)
        )
        ready_candidates = select_ready_tasks(
            selection_pool,
            completed_ids=completed,
            max_concurrent=1,
        )
        ready = tuple(
            item for item in ready_candidates
            if item.reconnaissance_sha and item.reconnaissance_base_sha
        )
        if not ready:
            return recovered, None
        selected = ready[0]
        claimed = claim_task(
            recovered, selected.task_id, owner, claim_now, lease_seconds,
        )
        return claimed, selected.task_id

    try:
        claimed_version, selected_task_id, _ = mutate_snapshot(
            store, prepare, max_attempts=8,
        )
    except LedgerConflictError:
        return DispatchResult(
            "ledger_conflict", owner=owner,
            detail="Ledger remained busy after bounded claim retries; no task was started",
        )
    if selected_task_id is None:
        return DispatchResult(
            "idle", detail="No queued task has satisfied dependencies and reconnaissance",
        )
    claimed_task = next(
        item for item in claimed_version.snapshot.tasks
        if item.task_id == selected_task_id
    )

    try:
        heartbeat_executor = LeaseHeartbeatExecutor(
            store, executor, owner=owner, lease_seconds=lease_seconds,
            heartbeat_interval_seconds=heartbeat_interval, clock=clock,
        )
        published_pull_request: int | None = None
        outcome = heartbeat_executor(claimed_task)
        if not isinstance(outcome, ExecutionOutcome) or not isinstance(outcome.success, bool):
            outcome = ExecutionOutcome(False, FailureKind.INVALID_OUTPUT, "Executor returned an invalid outcome")
        elif outcome.awaiting_review:
            try:
                published_pull_request = decode_review_checkpoint(outcome.checkpoint).pull_request
                if outcome.success:
                    raise ValueError("Review-wait outcome cannot also claim success")
            except ValueError:
                outcome = ExecutionOutcome(False, FailureKind.INVALID_OUTPUT, "Review checkpoint failed validation")
        elif outcome.success and str(getattr(claimed_task, "role", "")) == Role.DATA_COMPLETION.value:
            if not _valid_completion_artifact(outcome):
                outcome = ExecutionOutcome(
                    False, FailureKind.INVALID_OUTPUT,
                    "Completion artifact failed verification",
                )
        elif outcome.success and completion_evidence_errors(outcome.completion):
            outcome = ExecutionOutcome(False, FailureKind.INVALID_OUTPUT, "Completion evidence failed verification")
    except Exception as exc:  # noqa: BLE001 - convert safely; never persist exception text
        outcome = ExecutionOutcome(
            False,
            FailureKind.UNKNOWN,
            f"Executor raised {type(exc).__name__}; operator diagnosis required",
        )

    if not outcome.success and not outcome.awaiting_review:
        try:
            failure = FailureKind(outcome.failure_kind)
        except (TypeError, ValueError):
            failure = FailureKind.UNKNOWN
        safe_detail = _safe_failure_detail(failure, outcome.message)
    else:
        failure = None
        safe_detail = ""

    def settle(snapshot: LedgerSnapshot):
        current_claim = next(
            (claim for claim in snapshot.claims if claim.task_id == selected_task_id),
            None,
        )
        if current_claim is None or current_claim.owner != owner:
            return snapshot, (
                "lease_lost",
                "Execution ended but the durable claim is no longer owned by this worker",
            )
        finished_at = current_clock()
        if outcome.awaiting_review:
            released = finish_task(
                snapshot, selected_task_id, owner, finished_at, success=False,
                error="Awaiting independent review and exact-head checks",
            )
            tasks = {item.task_id: item for item in released.tasks}
            tasks[selected_task_id] = replace(
                tasks[selected_task_id], status=TaskStatus.AWAITING_REVIEW,
                checkpoint=outcome.checkpoint, pull_request=published_pull_request,
                last_error="", owner=None,
            )
            settled = LedgerSnapshot(
                tasks=tuple(tasks[item.task_id] for item in released.tasks),
                claims=released.claims,
            )
            return settled, (
                TaskStatus.AWAITING_REVIEW.value,
                "PR published; awaiting exact-head checks and independent review",
            )
        if outcome.success:
            settled = finish_task(
                snapshot, selected_task_id, owner, finished_at, success=True,
            )
            return settled, ("completed", "Task completed")

        released = finish_task(
            snapshot, selected_task_id, owner, finished_at,
            success=False, error=safe_detail,
        )
        tasks = {item.task_id: item for item in released.tasks}
        failed_task = apply_failure(
            tasks[selected_task_id], failure or FailureKind.UNKNOWN, safe_detail,
        )
        tasks[selected_task_id] = replace(failed_task, owner=None)
        settled = LedgerSnapshot(
            tasks=tuple(tasks[item.task_id] for item in released.tasks),
            claims=released.claims,
        )
        repair_detail = ""
        if tasks[selected_task_id].status is TaskStatus.FAILED and outcome.repair_request is not None:
            try:
                plan = enqueue_repair_task(settled, selected_task_id, outcome.repair_request)
            except (TypeError, ValueError):
                repair_detail = "; malformed repair metadata ignored"
            else:
                settled = plan.snapshot
                if plan.created:
                    repair_detail = f"; repair task {plan.repair_task_id} queued for fresh reconnaissance"
        return settled, (
            tasks[selected_task_id].status.value,
            f"Task failed ({(failure or FailureKind.UNKNOWN).value}){repair_detail}",
        )

    try:
        _, (status, detail), _ = mutate_snapshot(
            store, settle, max_attempts=8,
        )
    except LedgerConflictError:
        return DispatchResult(
            "ledger_conflict", selected_task_id, owner,
            "Ledger remained busy during settlement; the task lease will expire and recover safely",
        )
    except ValueError:
        return DispatchResult(
            "lease_lost", selected_task_id, owner,
            "Execution ended after the durable lease expired; result was not settled",
        )
    return DispatchResult(status, selected_task_id, owner, detail)
