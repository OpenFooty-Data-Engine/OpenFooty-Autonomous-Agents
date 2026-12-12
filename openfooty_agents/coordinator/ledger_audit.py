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

ABANDONED_PR = "abandoned_pull_request"
MODEL_CONTRACT = "model_output_contract"
ISOLATED_TESTS = "isolated_test_failure"
SANDBOX_ACCEPTANCE = "sandbox_acceptance_mismatch"
CLOSED_REPAIR = "closed_repair_target"
WEAKENED_TESTS = "weakened_test_coverage"
INFRASTRUCTURE = "infrastructure_or_transient"
UNCLASSIFIED = "unclassified"

# Ordered: the first matching prefix wins, so a specific reason is never
# swallowed by a broader one.
_RULES: tuple[tuple[str, str], ...] = (
    ("Published pull request was closed without merge", ABANDONED_PR),
    ("Reviewed pull request is closed; a repair cannot be published", CLOSED_REPAIR),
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

    @property
    def category(self) -> str:
        return classify(self.reason)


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
