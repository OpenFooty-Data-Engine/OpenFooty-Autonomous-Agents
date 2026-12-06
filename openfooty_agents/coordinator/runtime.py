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
from openfooty_agents.coordinator.ledger import LedgerSnapshot, validate_snapshot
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


def scan_next_ready_task_once(store, scanner: ReconnaissanceScanner) -> ReconnaissanceResult:
    """Scan the highest-priority ready task and persist repo/commit-bound evidence."""
    if not callable(scanner):
        raise TypeError("A repository reconnaissance scanner is required")
    version = store.load()
    snapshot = version.snapshot
    completed = {
        task.task_id for task in snapshot.tasks
        if task.status is TaskStatus.COMPLETED
    }
    ready = select_ready_tasks(
        snapshot.tasks,
        completed_ids=completed,
        max_concurrent=1,
    )
    if not ready:
        return ReconnaissanceResult()
    task = ready[0]
    report = scanner(task)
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
    scanned = attach_reconnaissance(task, scan_id, base_sha)
    if (
        scanned.reconnaissance_sha == task.reconnaissance_sha
        and scanned.reconnaissance_base_sha == task.reconnaissance_base_sha
    ):
        return ReconnaissanceResult(task.task_id, scan_id, base_sha, False)
    updated_tasks = tuple(
        scanned if item.task_id == task.task_id else item
        for item in snapshot.tasks
    )
    updated = LedgerSnapshot(updated_tasks, snapshot.claims)
    validate_snapshot(updated)
    store.save(updated, expected_blob_sha=version.blob_sha)
    return ReconnaissanceResult(task.task_id, scan_id, base_sha, True)


@dataclass(frozen=True)
class RuntimeCycleResult:
    review: ReviewReconcileResult
    reconnaissance: ReconnaissanceResult
    dispatch: DispatchResult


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
) -> RuntimeCycleResult:
    """Reconcile review, scan a ready task, then dispatch at most one task.

    Review reconciliation is intentionally first. A published PR is never sent
    back through patch generation while it awaits checks or trusted review. The
    scanner must return a clean, complete, read-only report for the exact task
    repository and current commit before dispatch is allowed.
    Ledger conflicts and storage failures propagate; this function never retries
    stale writes. Production callers must serialize invocations across workers
    using a shared GitHub Actions concurrency group or equivalent lock.
    """
    review_result = reconcile_review_once(store, evidence_reader)
    reconnaissance_result = scan_next_ready_task_once(store, reconnaissance)
    dispatch_result = dispatch_once(
        store,
        executor,
        owner=owner,
        now=now,
        lease_seconds=lease_seconds,
        clock=clock,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
    )
    return RuntimeCycleResult(
        review=review_result,
        reconnaissance=reconnaissance_result,
        dispatch=dispatch_result,
    )
