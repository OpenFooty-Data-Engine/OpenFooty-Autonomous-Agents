"""One bounded coordinator cycle for staged task execution and PR review.

The cycle reconciles published PRs before claiming at most one new task. It does
not create tasks, perform repository reconnaissance, provision sandboxes, or
start background scheduling; those remain explicit runtime responsibilities.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from openfooty_agents.coordinator.review import (
    EvidenceReader,
    ReviewReconcileResult,
    reconcile_review_once,
)
from openfooty_agents.coordinator.worker import (
    DispatchResult,
    Executor,
    dispatch_once,
)


@dataclass(frozen=True)
class RuntimeCycleResult:
    review: ReviewReconcileResult
    dispatch: DispatchResult


def run_cycle(
    store,
    executor: Executor,
    evidence_reader: EvidenceReader,
    *,
    owner: str,
    now: datetime,
    lease_seconds: int = 900,
    clock: Callable[[], datetime] | None = None,
    heartbeat_interval_seconds: int | None = None,
) -> RuntimeCycleResult:
    """Reconcile review checkpoints, then dispatch no more than one ready task.

    Review reconciliation is intentionally first. A published PR is never sent
    back through patch generation while it awaits checks or trusted review.
    Ledger conflicts and storage failures propagate; this function never retries
    stale writes. Production callers must serialize invocations across workers
    using a shared GitHub Actions concurrency group or equivalent lock.
    """
    review_result = reconcile_review_once(store, evidence_reader)
    dispatch_result = dispatch_once(
        store,
        executor,
        owner=owner,
        now=now,
        lease_seconds=lease_seconds,
        clock=clock,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
    )
    return RuntimeCycleResult(review=review_result, dispatch=dispatch_result)
