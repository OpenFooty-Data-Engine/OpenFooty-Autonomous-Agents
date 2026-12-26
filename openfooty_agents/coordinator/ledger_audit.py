"""Classify terminal task records so a failure count becomes a diagnosis.

A raw "37 failed" is not actionable: a review record for a superseded pull
request and a model that could not produce a contract-shaped proposal are both
terminal, and only one of them is an engineering defect. This module maps the
fixed, parser-authored failure reasons the coordinator already stores onto
categories, and reports them by role.
"""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable, Mapping

from openfooty_agents.coordinator.failures import (
    ABANDONED_PULL_REQUEST, BASE_DESCENT_MISMATCH, CLOSED_REPAIR_TARGET,
    EVIDENCE_UNPROVEN, INFRASTRUCTURE_OR_TRANSIENT, ISOLATED_TEST_FAILURE,
    MODEL_OUTPUT_CONTRACT, SANDBOX_ACCEPTANCE_MISMATCH, UNCLASSIFIED,
    WEAKENED_TEST_COVERAGE, category_for,
)

ABANDONED_PR = ABANDONED_PULL_REQUEST
MODEL_CONTRACT = MODEL_OUTPUT_CONTRACT
ISOLATED_TESTS = ISOLATED_TEST_FAILURE
SANDBOX_ACCEPTANCE = SANDBOX_ACCEPTANCE_MISMATCH
CLOSED_REPAIR = CLOSED_REPAIR_TARGET
WEAKENED_TESTS = WEAKENED_TEST_COVERAGE
INFRASTRUCTURE = INFRASTRUCTURE_OR_TRANSIENT

# Ordered: the first matching prefix wins, so a specific reason is never
# swallowed by a broader one.
_RULES: tuple[tuple[str, str], ...] = (
    ("Published pull request was closed without merge", ABANDONED_PR),
    ("Reviewed pull request is closed; a repair cannot be published", CLOSED_REPAIR),
    # The two dominant terminal reasons in the live ledger. They are evidence
    # bookkeeping, not engineering defects, and must never read as unclassified.
    ("Merged pull request lacks valid exact-head completion evidence", EVIDENCE_UNPROVEN),
    ("Merged pull request does not descend from the tested base", BASE_DESCENT_MISMATCH),
    ("PR commit parent does not match the tested review checkpoint", BASE_DESCENT_MISMATCH),
    ("Published PR tree does not match the tested review checkpoint", EVIDENCE_UNPROVEN),
    ("Review checkpoint is invalid", EVIDENCE_UNPROVEN),
    ("Task claim lease expired before a terminal result", INFRASTRUCTURE),
    ("Patch weakens test coverage", WEAKENED_TESTS),
    ("Model proposal rejected by patch contract", MODEL_CONTRACT),
    ("Model proposal did not satisfy the strict patch contract", MODEL_CONTRACT),
    ("No configured provider returned a proposal", MODEL_CONTRACT),
    ("Patch did not satisfy the deterministic sandbox acceptance criteria", SANDBOX_ACCEPTANCE),
    ("Isolated patch validation or trusted tests did not pass", ISOLATED_TESTS),
    ("Executor failed (invalid_output)", MODEL_CONTRACT),
    ("Executor failed (transient", INFRASTRUCTURE),
    ("Executor failed (quota", INFRASTRUCTURE),
    ("Executor failed (configuration", INFRASTRUCTURE),
)


def classify(reason: str) -> str:
    """Map a stored failure reason onto a category."""
    text = (reason or "").strip()
    for prefix, category in _RULES:
        if text.startswith(prefix):
            return category
    return UNCLASSIFIED


@dataclass(frozen=True)
class Record:
    task_id: str
    role: str
    attempts: int
    status: str
    reason: str
    # Written by the coordinator when the failure happened. Older records have
    # no class and fall back to the reason text below.
    failure_class: str = ""

    @property
    def category(self) -> str:
        return category_for(self.failure_class) or classify(self.reason)


@dataclass
class AuditReport:
    total: int
    by_status: Mapping[str, int]
    by_category: Mapping[str, int]
    by_role_category: Mapping[str, Mapping[str, int]]
    records: tuple[Record, ...] = field(default_factory=tuple)

    def engineering_failures(self) -> tuple[Record, ...]:
        """Failures that are defects in the engineering lane, not housekeeping."""
        return tuple(
            record for record in self.records
            if record.status == "failed"
            and record.role == "engineering"
            and record.category != ABANDONED_PR
        )

    def as_dict(self) -> dict:
        return {
            "total": self.total,
            "by_status": dict(sorted(self.by_status.items())),
            "by_category": dict(sorted(self.by_category.items())),
            "by_role_category": {
                role: dict(sorted(categories.items()))
                for role, categories in sorted(self.by_role_category.items())
            },
            "engineering_failures": len(self.engineering_failures()),
        }


def _records(tasks: Iterable[dict]) -> tuple[Record, ...]:
    records = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        records.append(Record(
            task_id=str(task.get("task_id", "")),
            role=str(task.get("role", "")),
            attempts=int(task.get("attempts", 0) or 0),
            status=str(task.get("status", "")),
            reason=str(task.get("last_error") or ""),
            failure_class=str(task.get("failure_class") or ""),
        ))
    return tuple(records)


def audit_ledger(snapshot: Mapping) -> AuditReport:
    """Summarise a decoded ledger snapshot."""
    tasks = snapshot.get("tasks", []) if isinstance(snapshot, Mapping) else []
    if not isinstance(tasks, (list, tuple)):
        tasks = []
    records = _records(tasks)
    by_status = Counter(record.status for record in records)
    by_category = Counter(record.category for record in records if record.status == "failed")
    by_role_category: dict[str, Counter] = {}
    for record in records:
        if record.status != "failed":
            continue
        by_role_category.setdefault(record.role, Counter())[record.category] += 1
    return AuditReport(
        total=len(records),
        by_status=by_status,
        by_category=by_category,
        by_role_category=by_role_category,
        records=records,
    )


def audit_ledger_file(path) -> AuditReport:
    from pathlib import Path

    return audit_ledger(json.loads(Path(path).read_text(encoding="utf-8")))
