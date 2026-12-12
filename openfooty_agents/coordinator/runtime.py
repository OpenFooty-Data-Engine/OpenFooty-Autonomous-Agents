"""One bounded coordinator cycle for staged task execution and PR review.

The cycle reconciles published PRs, scans the highest-priority ready task, then
claims at most one task. It does not create tasks, provision sandboxes, or start
background scheduling; those remain explicit runtime responsibilities.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import re
from typing import Callable, Mapping

from openfooty_agents.coordinator.review import (
    EvidenceReader,
    ReviewReconcileResult,
    reconcile_review_once,
)
from openfooty_agents.coordinator.ledger import LedgerSnapshot, mutate_snapshot
from openfooty_agents.coordinator.scheduler import TaskStatus, attach_reconnaissance, select_ready_tasks
from openfooty_agents.coordinator.worker import (
    DispatchResult,
    Executor,
    dispatch_once,
)


@dataclass(frozen=True)
class ReconnaissanceResult:
    task_id: str | None = None
    scan_id: str | None = None
    base_sha: str | None = None
    updated: bool = False


ReconnaissanceScanner = Callable[[object], Mapping[str, object]]
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}$")


def scan_next_ready_task_once(
    store,
    scanner: ReconnaissanceScanner,
    *,
    repair_only: bool = False,
    execution_repositories: tuple[str, ...] | None = None,
) -> ReconnaissanceResult:
    """Scan the highest-priority ready task and persist repo/commit-bound evidence."""
    if not callable(scanner):
        raise TypeError("A repository reconnaissance scanner is required")
    version = store.load()
    snapshot = version.snapshot
    completed = {
        task.task_id for task in snapshot.tasks
        if task.status is TaskStatus.COMPLETED
    }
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
    selection_pool = tuple(
        task for task in snapshot.tasks
        if (task.repair_of is not None) == repair_only
        and (allowed_repositories is None or task.repository in allowed_repositories)
    )
    ready = select_ready_tasks(
        selection_pool,
        completed_ids=completed,
        max_concurrent=1,
    )
    if not ready:
        return ReconnaissanceResult()
    task = ready[0]
    report = scanner(task)
    if report is None:
        # The scanner could not produce evidence for this task (a deleted repair
        # branch, for example) and has already recorded the task-level failure.
        return ReconnaissanceResult()
    if not isinstance(report, Mapping):
        raise ValueError("Reconnaissance scanner must return a structured scan report")
    if report.get("schema_version") != 1 or not isinstance(report.get("inventory"), list):
        raise ValueError("Reconnaissance report has an unsupported or incomplete schema")
    if report.get("repository") != task.repository:
        raise ValueError("Reconnaissance report belongs to a different repository")
    git = report.get("git")
    if not isinstance(git, Mapping):
        raise ValueError("Reconnaissance report omitted Git commit evidence")
    scan_id = report.get("scan_id")
    base_sha = git.get("head_sha")
    if not isinstance(scan_id, str) or not _SHA256.fullmatch(scan_id):
        raise ValueError("Reconnaissance report omitted a full SHA-256 scan ID")
    canonical_report = dict(report)
    canonical_report.pop("scan_id", None)
    canonical = json.dumps(
        canonical_report, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    expected_scan_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if scan_id != expected_scan_id:
        raise ValueError("Reconnaissance report digest does not match its contents")
    if not isinstance(base_sha, str) or not _COMMIT_SHA.fullmatch(base_sha):
        raise ValueError("Reconnaissance report omitted a full Git commit SHA")
    if git.get("working_tree_status") != "":
        raise ValueError("Reconnaissance requires a clean checkout")
    policy = report.get("scan_policy")
    if not isinstance(policy, Mapping) or (
        policy.get("read_only") is not True
        or policy.get("repository_code_executed") is not False
        or policy.get("secret_file_contents_read") is not False
    ):
        raise ValueError("Reconnaissance report does not prove the required safe scan policy")
    if report.get("inventory_truncated") is not False:
        raise ValueError("Reconnaissance inventory must be complete before dispatch")
    def attach(snapshot_now: LedgerSnapshot):
        current = next((item for item in snapshot_now.tasks if item.task_id == task.task_id), None)
        if current is None or current.status is not TaskStatus.QUEUED:
            return snapshot_now, False
        if current.reconnaissance_sha and current.reconnaissance_base_sha == base_sha:
            return snapshot_now, False
        scanned = attach_reconnaissance(current, scan_id, base_sha)
        updated_tasks = tuple(
            scanned if item.task_id == task.task_id else item
            for item in snapshot_now.tasks
        )
        return LedgerSnapshot(updated_tasks, snapshot_now.claims), True

    _, updated, _ = mutate_snapshot(store, attach, max_attempts=8)
    return ReconnaissanceResult(task.task_id, scan_id, base_sha, updated)


@dataclass(frozen=True)
class RuntimeCycleResult:
    review: ReviewReconcileResult
    reconnaissance: ReconnaissanceResult
    dispatch: DispatchResult
    # One (scan, dispatch) pair per task attempted this cycle. The two fields
    # above mirror the first pair so single-task callers are unaffected.
    rounds: tuple[tuple[ReconnaissanceResult, DispatchResult], ...] = ()


def run_cycle(
    store,
    executor: Executor,
    evidence_reader: EvidenceReader,
    reconnaissance: ReconnaissanceScanner,
    *,
    owner: str,
    now: datetime,
    lease_seconds: int = 900,
    clock: Callable[[], datetime] | None = None,
    heartbeat_interval_seconds: int | None = None,
    repair_only: bool = False,
    review_repositories: tuple[str, ...] | None = None,
    execution_repositories: tuple[str, ...] | None = None,
    max_tasks_per_cycle: int = 1,
) -> RuntimeCycleResult:
    """Reconcile review, then scan and dispatch up to a bounded number of tasks.

    Review reconciliation is intentionally first. A published PR is never sent
    back through patch generation while it awaits checks or trusted review. The
    scanner must return a clean, complete, read-only report for the exact task
    repository and current commit before dispatch is allowed.
    Ledger mutations use bounded CAS retries and revalidate the task remains queued
    before attaching scan evidence. Duplicate read-only scans are harmless; only
    one exact snapshot is persisted.

    Tasks are still executed one at a time. A higher bound only means this cycle
    repeats scan-then-dispatch, so the next task is chosen after the previous one
    settled and the existing path-lock, lease and CAS rules see real state.
    """
    if (
        isinstance(max_tasks_per_cycle, bool)
        or not isinstance(max_tasks_per_cycle, int)
        or not 1 <= max_tasks_per_cycle <= 3
    ):
        raise ValueError("max_tasks_per_cycle must be an integer between 1 and 3")
    review_result = reconcile_review_once(store, evidence_reader, repositories=review_repositories)
    rounds: list[tuple[ReconnaissanceResult, DispatchResult]] = []
    for _ in range(max_tasks_per_cycle):
        reconnaissance_result = scan_next_ready_task_once(
            store, reconnaissance, repair_only=repair_only,
            execution_repositories=execution_repositories,
        )
        dispatch_result = dispatch_once(
            store,
            executor,
            owner=owner,
            now=now,
            lease_seconds=lease_seconds,
            clock=clock,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            repair_only=repair_only,
            execution_repositories=execution_repositories,
        )
        rounds.append((reconnaissance_result, dispatch_result))
        if dispatch_result.task_id is None or dispatch_result.status in {"lease_lost", "ledger_conflict"}:
            break
    first_reconnaissance, first_dispatch = rounds[0]
    return RuntimeCycleResult(
        review=review_result,
        reconnaissance=first_reconnaissance,
        dispatch=first_dispatch,
        rounds=tuple(rounds),
    )
