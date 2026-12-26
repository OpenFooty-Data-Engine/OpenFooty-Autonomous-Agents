"""One failure vocabulary shared by the scheduler, reviewer, ledger and monitor.

Failure detail used to live only in ``last_error`` prose, so a diagnosis was a
prefix match over English. Every terminal transition now stores a class beside
the text: the class is written where the failure is known, and the text stays
for the operator.
"""
from __future__ import annotations

from openfooty_agents.providers.routing import FailureKind

# Terminal classes owned by the coordinator rather than by a provider lane.
PULL_REQUEST_CLOSED = "pull_request_closed"
BASE_MOVED = "base_moved"
EVIDENCE_STALE = "evidence_stale"
LEASE_EXPIRED = "lease_expired"

COORDINATOR_CLASSES = frozenset({
    PULL_REQUEST_CLOSED, BASE_MOVED, EVIDENCE_STALE, LEASE_EXPIRED,
})
MODEL_CLASSES = frozenset(kind.value for kind in FailureKind)
FAILURE_CLASSES = MODEL_CLASSES | COORDINATOR_CLASSES

# Diagnosis categories. Kept here so the class table and the category table
# cannot drift; ``coordinator.ledger_audit`` re-exports them.
ABANDONED_PULL_REQUEST = "abandoned_pull_request"
BASE_DESCENT_MISMATCH = "base_descent_mismatch"
EVIDENCE_UNPROVEN = "evidence_unproven"
INFRASTRUCTURE_OR_TRANSIENT = "infrastructure_or_transient"
ISOLATED_TEST_FAILURE = "isolated_test_failure"
MODEL_OUTPUT_CONTRACT = "model_output_contract"
SANDBOX_ACCEPTANCE_MISMATCH = "sandbox_acceptance_mismatch"
CLOSED_REPAIR_TARGET = "closed_repair_target"
WEAKENED_TEST_COVERAGE = "weakened_test_coverage"
UNCLASSIFIED = "unclassified"

# A stored class decides the category. Unknown is deliberately absent: an
# unclassified failure must still be classified by its recorded reason.
CATEGORY_BY_CLASS = {
    PULL_REQUEST_CLOSED: ABANDONED_PULL_REQUEST,
    EVIDENCE_STALE: EVIDENCE_UNPROVEN,
    BASE_MOVED: BASE_DESCENT_MISMATCH,
    LEASE_EXPIRED: INFRASTRUCTURE_OR_TRANSIENT,
    FailureKind.TRANSIENT.value: INFRASTRUCTURE_OR_TRANSIENT,
    FailureKind.QUOTA_EXHAUSTED.value: INFRASTRUCTURE_OR_TRANSIENT,
    FailureKind.COOLDOWN.value: INFRASTRUCTURE_OR_TRANSIENT,
    FailureKind.CONFIGURATION.value: INFRASTRUCTURE_OR_TRANSIENT,
    FailureKind.PERMISSION.value: INFRASTRUCTURE_OR_TRANSIENT,
    FailureKind.INVALID_OUTPUT.value: MODEL_OUTPUT_CONTRACT,
    FailureKind.REFUSAL.value: MODEL_OUTPUT_CONTRACT,
}


def validate_failure_class(value: object) -> str:
    """Return the class unchanged, or raise for anything outside the vocabulary."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or value not in FAILURE_CLASSES:
        raise ValueError("Failure class must be a known failure kind")
    return value


def category_for(failure_class: object) -> str | None:
    """Return the diagnosis category for a stored class, or None when unknown."""
    if not isinstance(failure_class, str):
        return None
    return CATEGORY_BY_CLASS.get(failure_class)
