"""Tests for G1-B KPI measurement and the G1-C activation gate."""
from __future__ import annotations

import copy

import pytest

from openfooty_agents.execution.completion_kpi import (
    ACTIVATION_CRITERIA,
    SEVEN_KPIS,
    build_activation_record,
    build_kpi_report,
    evaluate_activation,
    write_activation_record,
)


def _runs(count=60, competition_count=2, **overrides):
    rows = []
    for index in range(count):
        row = {
            "competition_id": f"competition-{index % competition_count}",
            "fixture_id": f"fixture-{index}",
            "queued_fields": 10,
            "accepted_fields": 6,
            "verified_fields": 6,
            "incorrect_fields": 0,
            "identity_candidates": 2,
            "identity_conflicts": 0,
            "requests": 4,
            "tokens": 1000,
            "latency_seconds": 30,
            "provider_disagreements": 1,
            "resolved_disagreements": 1,
        }
        row.update(overrides)
        rows.append(row)
    return rows


def _approved_policy(report, *, thresholds_status="APPROVED", overrides=None):
    thresholds = {
        "status": thresholds_status,
        "min_observations": 50,
        "min_competitions": 2,
        "min_verified_fields": 100,
        "min_missing_field_recovery_rate": 0.5,
        "min_evidence_verification_rate": 0.9,
        "max_incorrect_completion_rate": 0.02,
        "max_canonical_identity_conflict_rate": 0.05,
        "max_requests_per_completed_fixture": 5.0,
        "max_completion_latency_seconds": 120.0,
        "min_provider_disagreement_resolution_rate": 0.8,
    }
    policy = {
        "gemini_live": {
            "scheduled_live_enabled": True,
            "g1c_status": "APPROVED",
            "activation": {
                "approved_threshold_record": {
                    "status": "APPROVED",
                    "approved_by": "owner",
                    "approved_at_utc": "2026-12-14T00:00:00Z",
                    "evaluation_period": {"start": "2026-11-01", "end": "2026-12-01"},
                    "thresholds": thresholds,
                },
                "evaluation_period": {"start": "2026-11-01", "end": "2026-12-01"},
                "kpi_report": {"report_sha256": report["report_sha256"]},
            },
        }
    }
    if overrides:
        policy["gemini_live"].update(overrides)
    return policy


def test_report_contains_the_seven_kpis_and_counts():
    report = build_kpi_report(
        _runs(), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"}
    )
    assert set(report["kpis"]) == set(SEVEN_KPIS)
    assert report["observations"] == 60
    assert report["competitions"] == ["competition-0", "competition-1"]
    assert report["kpis"]["missing_field_recovery_rate"] == 0.6
    assert report["kpis"]["evidence_verification_rate"] == 1.0
    assert report["kpis"]["requests_per_completed_fixture"] == 4.0
    assert report["kpis"]["completion_latency_seconds"] == 30.0


def test_default_policy_is_not_activated():
    report = build_kpi_report(_runs(), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
    decision = evaluate_activation(report, {"gemini_live": {"scheduled_live_enabled": False, "activation": {}}})
    assert decision["activated"] is False
    assert "SCHEDULED_LIVE_DISABLED" in decision["reasons"]
    assert "THRESHOLD_RECORD_MISSING_OR_OUTDATED" in decision["reasons"]


def test_pilot_only_evaluation_is_named():
    report = build_kpi_report(_runs(competition_count=1), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
    decision = evaluate_activation(report, _approved_policy(report))
    assert "PILOT_ONLY_EVALUATION" in decision["reasons"]


def test_insufficient_observations_and_coverage_are_named():
    report = build_kpi_report(_runs(count=10), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
    decision = evaluate_activation(report, _approved_policy(report))
    assert "INSUFFICIENT_OBSERVATIONS" in decision["reasons"]

    report = build_kpi_report(
        _runs(verified_fields=1, accepted_fields=6),
        evaluation_period={"start": "2026-11-01", "end": "2026-12-01"},
    )
    decision = evaluate_activation(report, _approved_policy(report))
    assert "INSUFFICIENT_EVIDENCE_COVERAGE" in decision["reasons"]


def test_unapproved_thresholds_are_named():
    report = build_kpi_report(_runs(), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
    decision = evaluate_activation(report, _approved_policy(report, thresholds_status="PENDING"))
    assert "THRESHOLDS_NOT_APPROVED" in decision["reasons"]


def test_below_threshold_kpi_is_named():
    report = build_kpi_report(
        _runs(accepted_fields=2),
        evaluation_period={"start": "2026-11-01", "end": "2026-12-01"},
    )
    decision = evaluate_activation(report, _approved_policy(report))
    assert "KPI_THRESHOLD_NOT_MET" in decision["reasons"]
    assert decision["checks"]["missing_field_recovery_rate"]["passed"] is False


def test_fully_approved_record_activates_only_with_matching_evidence():
    report = build_kpi_report(_runs(), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
    decision = evaluate_activation(report, _approved_policy(report))
    assert decision["activated"] is True
    assert decision["reasons"] == []

    tampered = copy.deepcopy(report)
    tampered["report_sha256"] = "0" * 64
    decision = evaluate_activation(tampered, _approved_policy(report))
    assert "KPI_REPORT_MISMATCH" in decision["reasons"]


def test_activation_record_contains_counts_and_is_immutable(tmp_path):
    report = build_kpi_report(_runs(), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
    policy = _approved_policy(report)
    record = build_activation_record(report, policy)
    assert record["decision"]["activated"] is True
    assert set(record["criteria"]) == set(ACTIVATION_CRITERIA)
    assert all(record["criteria"].values()) is True
    assert record["report"]["observations"] == 60
    assert record["report"]["counts"]["queued_fields"] == 600
    path = write_activation_record(record, tmp_path)
    assert write_activation_record(record, tmp_path) == path
    path.write_text("{}\n", encoding="utf-8")
    with pytest.raises(FileExistsError):
        write_activation_record(record, tmp_path)
