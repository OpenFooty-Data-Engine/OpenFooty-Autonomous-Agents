"""G1-B KPI measurement and the G1-C activation gate.

The gate is deliberately conservative: it needs an approved threshold record,
matching KPI evidence, representative competition coverage and sufficient
observations. A code default, environment variable or workflow edit cannot
enable scheduled Live completion.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

KPI_VERSION = "completion-kpi-v1"
SEVEN_KPIS = (
    "missing_field_recovery_rate",
    "evidence_verification_rate",
    "incorrect_completion_rate",
    "canonical_identity_conflict_rate",
    "requests_per_completed_fixture",
    "completion_latency_seconds",
    "provider_disagreement_resolution_rate",
)
DEFAULT_THRESHOLDS = {
    "min_observations": 50,
    "min_competitions": 2,
    "min_verified_fields": 100,
    "min_missing_field_recovery_rate": 0.50,
    "min_evidence_verification_rate": 0.90,
    "max_incorrect_completion_rate": 0.02,
    "max_canonical_identity_conflict_rate": 0.05,
    "max_requests_per_completed_fixture": 5.0,
    "max_completion_latency_seconds": 120.0,
    "min_provider_disagreement_resolution_rate": 0.80,
}
REQUIRED_THRESHOLD_KEYS = tuple(DEFAULT_THRESHOLDS)
COUNT_THRESHOLD_KEYS = frozenset({"min_observations", "min_competitions", "min_verified_fields"})
ACTIVATION_CRITERIA = (
    "demonstrated_missing_data_completion_improvement",
    "verified_evidence_for_completed_fields",
    "no_unacceptable_incorrect_data_increase",
    "controlled_api_and_execution_budgets",
    "reliable_retry_timeout_and_failure_handling",
    "auditable_investigation_and_completion_records",
    "successful_evaluation_across_representative_competitions",
)


class CompletionKPIError(ValueError):
    """The KPI input or activation record is malformed."""


def _canonical_sha256(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _utc(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def _sum(runs: Iterable[Mapping[str, Any]], key: str) -> int:
    total = 0
    for run in runs:
        value = run.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise CompletionKPIError(f"{key} must be a non-negative number")
        total += int(value)
    return total


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 6) if denominator else None


def build_kpi_report(
    runs: Iterable[Mapping[str, Any]],
    *,
    evaluation_period: Mapping[str, Any] | None = None,
    generated_at_utc: str | None = None,
) -> dict[str, Any]:
    """Compute the seven G1-B KPIs from per-fixture run records."""
    records = [dict(run) for run in runs if isinstance(run, Mapping)]
    if not records:
        raise CompletionKPIError("at least one run record is required")
    queued = _sum(records, "queued_fields")
    accepted = _sum(records, "accepted_fields")
    verified = _sum(records, "verified_fields")
    incorrect = _sum(records, "incorrect_fields")
    identity_candidates = _sum(records, "identity_candidates")
    identity_conflicts = _sum(records, "identity_conflicts")
    requests = _sum(records, "requests")
    tokens = _sum(records, "tokens")
    latency = sum(float(run.get("latency_seconds", 0) or 0) for run in records)
    disagreements = _sum(records, "provider_disagreements")
    resolved = _sum(records, "resolved_disagreements")
    completed_fixtures = sum(1 for run in records if int(run.get("accepted_fields", 0) or 0) > 0)
    competitions = sorted({
        str(run.get("competition_id") or "").strip()
        for run in records
        if str(run.get("competition_id") or "").strip()
    })
    generated = (generated_at_utc or datetime.now(timezone.utc).isoformat()).replace("+00:00", "Z")
    body = {
        "kpi_version": KPI_VERSION,
        "generated_at_utc": generated,
        "evaluation_period": dict(evaluation_period or {}),
        "observations": len(records),
        "completed_fixtures": completed_fixtures,
        "competitions": competitions,
        "counts": {
            "queued_fields": queued,
            "accepted_fields": accepted,
            "verified_fields": verified,
            "incorrect_fields": incorrect,
            "identity_candidates": identity_candidates,
            "identity_conflicts": identity_conflicts,
            "requests": requests,
            "tokens": tokens,
            "provider_disagreements": disagreements,
            "resolved_disagreements": resolved,
        },
        "kpis": {
            "missing_field_recovery_rate": _rate(accepted, queued),
            "evidence_verification_rate": _rate(verified, accepted),
            "incorrect_completion_rate": _rate(incorrect, accepted),
            "canonical_identity_conflict_rate": _rate(identity_conflicts, identity_candidates),
            "requests_per_completed_fixture": (
                round(requests / completed_fixtures, 6) if completed_fixtures else None
            ),
            "completion_latency_seconds": (
                round(latency / len(records), 6) if records else None
            ),
            "provider_disagreement_resolution_rate": _rate(resolved, disagreements),
        },
    }
    return {**body, "report_sha256": _canonical_sha256(body)}


def _report_hash_valid(report: Mapping[str, Any]) -> bool:
    digest = report.get("report_sha256")
    if not isinstance(digest, str) or len(digest) != 64:
        return False
    body = {key: value for key, value in report.items() if key != "report_sha256"}
    return _canonical_sha256(body) == digest


def _thresholds(activation: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str]:
    record = activation.get("approved_threshold_record")
    if not isinstance(record, Mapping):
        return None, "THRESHOLD_RECORD_MISSING_OR_OUTDATED"
    if record.get("status") != "APPROVED" or not record.get("approved_by") or not _utc(record.get("approved_at_utc")):
        return None, "THRESHOLD_RECORD_MISSING_OR_OUTDATED"
    thresholds = record.get("thresholds")
    if not isinstance(thresholds, Mapping) or thresholds.get("status") != "APPROVED":
        return None, "THRESHOLDS_NOT_APPROVED"
    if any(
        not isinstance(thresholds.get(key), (int, float))
        or isinstance(thresholds.get(key), bool)
        or not math.isfinite(thresholds[key])
        or thresholds[key] < 0
        or (key in COUNT_THRESHOLD_KEYS and not float(thresholds[key]).is_integer())
        for key in REQUIRED_THRESHOLD_KEYS
    ):
        return None, "THRESHOLDS_MALFORMED"
    return dict(thresholds), ""


def evaluate_activation(
    report: Mapping[str, Any],
    policy: Mapping[str, Any],
) -> dict[str, Any]:
    """Return the named G1-C activation decision and every failed criterion."""
    if not isinstance(report, Mapping):
        raise CompletionKPIError("report must be an object")
    live = policy.get("gemini_live")
    activation = live.get("activation") if isinstance(live, Mapping) else None
    if not isinstance(live, Mapping) or not isinstance(activation, Mapping):
        return {"activated": False, "reasons": ["ACTIVATION_RECORD_MISSING"], "checks": {}}
    reasons: list[str] = []
    checks: dict[str, Any] = {}

    checks["scheduled_live_enabled"] = live.get("scheduled_live_enabled") is True
    if not checks["scheduled_live_enabled"]:
        reasons.append("SCHEDULED_LIVE_DISABLED")

    thresholds, threshold_reason = _thresholds(activation)
    if threshold_reason:
        reasons.append(threshold_reason)
    checks["threshold_record"] = threshold_reason or "APPROVED"

    approved_report = activation.get("kpi_report")
    report_hash_valid = _report_hash_valid(report)
    checks["kpi_report_hash_valid"] = report_hash_valid
    report_matches = (
        report_hash_valid
        and isinstance(approved_report, Mapping)
        and approved_report.get("report_sha256") == report.get("report_sha256")
    )
    checks["kpi_report_matches"] = report_matches
    if not report_matches:
        reasons.append("KPI_REPORT_MISMATCH")

    approved_period = activation.get("evaluation_period")
    checks["evaluation_period_matches"] = (
        isinstance(approved_period, Mapping)
        and isinstance(report.get("evaluation_period"), Mapping)
        and dict(approved_period) == dict(report["evaluation_period"])
    )
    if not checks["evaluation_period_matches"]:
        reasons.append("THRESHOLD_RECORD_MISSING_OR_OUTDATED")

    competitions = report.get("competitions")
    if not isinstance(competitions, list):
        competitions = []
    observations = report.get("observations")
    if isinstance(observations, bool) or not isinstance(observations, int):
        observations = 0
    counts = report.get("counts")
    if not isinstance(counts, Mapping):
        counts = {}
    kpis = report.get("kpis")
    if not isinstance(kpis, Mapping):
        kpis = {}
    limits = thresholds or DEFAULT_THRESHOLDS
    minimum_competitions = int(limits["min_competitions"])
    minimum_observations = int(limits["min_observations"])
    minimum_verified = int(limits["min_verified_fields"])

    checks["competition_count"] = len(competitions)
    checks["minimum_competitions"] = minimum_competitions
    checks["competition_coverage_passed"] = len(competitions) >= minimum_competitions
    if not checks["competition_coverage_passed"]:
        reasons.append("PILOT_ONLY_EVALUATION")
    checks["observations"] = observations
    if observations < minimum_observations:
        reasons.append("INSUFFICIENT_OBSERVATIONS")
    verified_fields = counts.get("verified_fields")
    checks["verified_fields"] = (
        int(verified_fields)
        if isinstance(verified_fields, int) and not isinstance(verified_fields, bool)
        else 0
    )
    if checks["verified_fields"] < minimum_verified:
        reasons.append("INSUFFICIENT_EVIDENCE_COVERAGE")

    metric_checks = {
        "missing_field_recovery_rate": (
            "min_missing_field_recovery_rate", ">=",
        ),
        "evidence_verification_rate": ("min_evidence_verification_rate", ">="),
        "incorrect_completion_rate": ("max_incorrect_completion_rate", "<="),
        "canonical_identity_conflict_rate": ("max_canonical_identity_conflict_rate", "<="),
        "requests_per_completed_fixture": ("max_requests_per_completed_fixture", "<="),
        "completion_latency_seconds": ("max_completion_latency_seconds", "<="),
        "provider_disagreement_resolution_rate": (
            "min_provider_disagreement_resolution_rate", ">=",
        ),
    }
    for metric, (limit_key, direction) in metric_checks.items():
        value = kpis.get(metric)
        limit = limits.get(limit_key)
        passed = (
            isinstance(value, (int, float)) and not isinstance(value, bool)
            and isinstance(limit, (int, float)) and not isinstance(limit, bool)
            and (value >= limit if direction == ">=" else value <= limit)
        )
        checks[metric] = {"value": value, "limit": limit, "direction": direction, "passed": passed}
        if not passed:
            reasons.append("KPI_THRESHOLD_NOT_MET")

    ordered = sorted(set(reasons))
    return {"activated": not ordered, "reasons": ordered, "checks": checks}


def activation_criteria(report: Mapping[str, Any], decision: Mapping[str, Any]) -> dict[str, bool]:
    """Map the seven owner criteria to explicit booleans and KPI evidence."""
    checks = decision.get("checks") or {}

    def metric_passed(name: str) -> bool:
        value = checks.get(name)
        return isinstance(value, Mapping) and value.get("passed") is True

    return {
        "demonstrated_missing_data_completion_improvement": metric_passed("missing_field_recovery_rate"),
        "verified_evidence_for_completed_fields": metric_passed("evidence_verification_rate"),
        "no_unacceptable_incorrect_data_increase": metric_passed("incorrect_completion_rate"),
        "controlled_api_and_execution_budgets": (
            metric_passed("requests_per_completed_fixture")
            and metric_passed("completion_latency_seconds")
        ),
        "reliable_retry_timeout_and_failure_handling": metric_passed("provider_disagreement_resolution_rate"),
        "auditable_investigation_and_completion_records": checks.get("kpi_report_hash_valid") is True
        and checks.get("kpi_report_matches") is True,
        "successful_evaluation_across_representative_competitions": checks.get("competition_coverage_passed") is True,
    }


def build_activation_record(
    report: Mapping[str, Any],
    policy: Mapping[str, Any],
    decision: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the auditable G1-C record with counts, sample sizes and decision."""
    live = policy.get("gemini_live")
    activation = live.get("activation") if isinstance(live, Mapping) else {}
    active_decision = dict(decision) if isinstance(decision, Mapping) else evaluate_activation(report, policy)
    body = {
        "kpi_version": KPI_VERSION,
        "generated_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "report": dict(report),
        "decision": active_decision,
        "criteria": activation_criteria(report, active_decision),
        "approved_threshold_record": (activation or {}).get("approved_threshold_record"),
        "evaluation_period": (activation or {}).get("evaluation_period"),
    }
    return {**body, "record_sha256": _canonical_sha256(body)}


def write_activation_record(record: Mapping[str, Any], output_dir: str | Path) -> Path:
    """Write one immutable activation record keyed by its content hash."""
    if not isinstance(record, Mapping):
        raise CompletionKPIError("activation record must be an object")
    digest = str(record.get("record_sha256") or "")
    if len(digest) != 64:
        raise CompletionKPIError("record_sha256 is required")
    body = {key: value for key, value in record.items() if key != "record_sha256"}
    if _canonical_sha256(body) != digest:
        raise CompletionKPIError("record_sha256 does not match the activation record body")
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"completion_activation_{digest}.json"
    payload = json.dumps(dict(record), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if path.exists():
        if path.read_text(encoding="utf-8") != payload:
            raise FileExistsError(f"Refusing to overwrite a different activation record: {path}")
        return path
    path.write_text(payload, encoding="utf-8")
    return path
