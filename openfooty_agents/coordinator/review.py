"""Durable checkpoint and reconciliation for asynchronously reviewed PRs."""
from __future__ import annotations
from dataclasses import dataclass, replace
import json
import re
from typing import Protocol
from openfooty_agents.contracts.role_contract import ALLOWED_REPOSITORIES
from openfooty_agents.coordinator.completion import completion_evidence_errors
from openfooty_agents.coordinator.ledger import LedgerSnapshot, validate_snapshot
from openfooty_agents.coordinator.scheduler import TaskStatus

_SHA = re.compile(r"^[0-9a-f]{40}$")
_LOGIN = re.compile(r"^[A-Za-z0-9-]{1,39}$")

@dataclass(frozen=True)
class ReviewCheckpoint:
    repository: str
    pull_request: int
    tested_base_sha: str
    tested_tree_sha: str
    required_checks: tuple[str, ...]
    auditor_logins: tuple[str, ...]
    owner_signoff_required: bool = False
    owner_logins: tuple[str, ...] = ()

@dataclass(frozen=True)
class ReviewReconcileResult:
    completed_task_ids: tuple[str, ...]
    pending_task_ids: tuple[str, ...]
    blocked_task_ids: tuple[str, ...]

class EvidenceReader(Protocol):
    def read(self, **kwargs): ...

def validate_review_checkpoint(checkpoint: ReviewCheckpoint) -> None:
    if not isinstance(checkpoint, ReviewCheckpoint):
        raise ValueError("A typed review checkpoint is required")
    if checkpoint.repository not in ALLOWED_REPOSITORIES:
        raise ValueError("Review repository is outside the approved project scope")
    if isinstance(checkpoint.pull_request, bool) or not isinstance(checkpoint.pull_request, int) or checkpoint.pull_request < 1:
        raise ValueError("Review pull request number is invalid")
    if not _SHA.fullmatch(checkpoint.tested_base_sha or "") or not _SHA.fullmatch(checkpoint.tested_tree_sha or ""):
        raise ValueError("Review checkpoint requires full tested base and tree SHAs")
    for values, label in (
        (checkpoint.required_checks, "required checks"),
        (checkpoint.auditor_logins, "auditor logins"),
        (checkpoint.owner_logins, "owner logins"),
    ):
        if not isinstance(values, tuple) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f"Review checkpoint {label} must be non-empty strings")
        if len(values) != len(set(values)):
            raise ValueError(f"Review checkpoint {label} must be unique")
    if not checkpoint.required_checks or not checkpoint.auditor_logins:
        raise ValueError("Review checkpoint requires checks and at least one trusted auditor")
    if any(not _LOGIN.fullmatch(login) for login in checkpoint.auditor_logins + checkpoint.owner_logins):
        raise ValueError("Review checkpoint contains an invalid GitHub login")
    if not isinstance(checkpoint.owner_signoff_required, bool):
        raise ValueError("Owner sign-off setting must be boolean")
    if checkpoint.owner_signoff_required and not checkpoint.owner_logins:
        raise ValueError("Required owner sign-off needs at least one trusted owner login")

def encode_review_checkpoint(checkpoint: ReviewCheckpoint) -> str:
    validate_review_checkpoint(checkpoint)
    payload = {
        "version": 1, "repository": checkpoint.repository,
        "pull_request": checkpoint.pull_request,
        "tested_base_sha": checkpoint.tested_base_sha,
        "tested_tree_sha": checkpoint.tested_tree_sha,
        "required_checks": list(checkpoint.required_checks),
        "auditor_logins": list(checkpoint.auditor_logins),
        "owner_signoff_required": checkpoint.owner_signoff_required,
        "owner_logins": list(checkpoint.owner_logins),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if len(raw) > 1000:
        raise ValueError("Review checkpoint exceeds the ledger size limit")
    return raw

def decode_review_checkpoint(raw: str) -> ReviewCheckpoint:
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise ValueError
        checkpoint = ReviewCheckpoint(
            repository=payload["repository"], pull_request=payload["pull_request"],
            tested_base_sha=payload["tested_base_sha"], tested_tree_sha=payload["tested_tree_sha"],
            required_checks=tuple(payload["required_checks"]),
            auditor_logins=tuple(payload["auditor_logins"]),
            owner_signoff_required=payload.get("owner_signoff_required", False),
            owner_logins=tuple(payload.get("owner_logins", ())),
        )
        validate_review_checkpoint(checkpoint)
        if len(raw) > 1000:
            raise ValueError
        return checkpoint
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise ValueError("Stored review checkpoint is invalid") from None

def _evidence_matches_checkpoint(evidence, checkpoint: ReviewCheckpoint) -> bool:
    """Bind the returned packet to the exact checkpoint and trusted reviewer."""
    if getattr(evidence, "repository", None) != checkpoint.repository:
        return False
    if getattr(evidence, "pull_request", None) != checkpoint.pull_request:
        return False
    if getattr(evidence, "tested_base_sha", None) != checkpoint.tested_base_sha:
        return False
    if getattr(evidence, "tested_tree_sha", None) != checkpoint.tested_tree_sha:
        return False
    required = getattr(evidence, "required_checks", None)
    if not isinstance(required, tuple) or set(required) != set(checkpoint.required_checks):
        return False
    review = getattr(evidence, "independent_review", None)
    if getattr(review, "reviewer_id", None) not in checkpoint.auditor_logins:
        return False
    return True


def reconcile_review_once(store, evidence_reader: EvidenceReader) -> ReviewReconcileResult:
    """Complete only tasks whose current GitHub evidence passes the exact-head gate."""
    version = store.load()
    snapshot = version.snapshot
    tasks = {task.task_id: task for task in snapshot.tasks}
    completed, pending, blocked = [], [], []
    changed = False
    for task in snapshot.tasks:
        if task.status is not TaskStatus.AWAITING_REVIEW:
            continue
        try:
            checkpoint = decode_review_checkpoint(task.checkpoint)
        except ValueError:
            tasks[task.task_id] = replace(
                task, status=TaskStatus.BLOCKED, owner=None,
                last_error="Review checkpoint is invalid; operator repair required",
            )
            blocked.append(task.task_id)
            changed = True
            continue
        try:
            evidence = evidence_reader.read(
                repository=checkpoint.repository, pull_request=checkpoint.pull_request,
                tested_base_sha=checkpoint.tested_base_sha,
                tested_tree_sha=checkpoint.tested_tree_sha,
                required_checks=checkpoint.required_checks,
                auditor_logins=checkpoint.auditor_logins,
                owner_signoff_required=checkpoint.owner_signoff_required,
                owner_logins=checkpoint.owner_logins,
            )
        except Exception:
            pending.append(task.task_id)
            continue
        if not _evidence_matches_checkpoint(evidence, checkpoint):
            pending.append(task.task_id)
            continue
        if completion_evidence_errors(evidence):
            pending.append(task.task_id)
            continue
        tasks[task.task_id] = replace(
            task, status=TaskStatus.COMPLETED, owner=None, checkpoint="", last_error="",
        )
        completed.append(task.task_id)
        changed = True
    if changed:
        updated = LedgerSnapshot(
            tuple(tasks[item.task_id] for item in snapshot.tasks), snapshot.claims,
        )
        validate_snapshot(updated)
        store.save(updated, expected_blob_sha=version.blob_sha)
    return ReviewReconcileResult(tuple(completed), tuple(pending), tuple(blocked))
