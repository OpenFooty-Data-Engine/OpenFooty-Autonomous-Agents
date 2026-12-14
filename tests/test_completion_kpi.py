"""Tests for G1-B KPI measurement and the G1-C activation gate."""
from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from openfooty_agents.execution.completion_kpi import (
    ACTIVATION_CRITERIA,
    SEVEN_KPIS,
    CompletionKPIError,
    activation_criteria,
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


class CompletionKPITests(unittest.TestCase):
    def test_report_contains_the_seven_kpis_and_counts(self):
        report = build_kpi_report(
            _runs(), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"}
        )
        self.assertEqual(set(report["kpis"]), set(SEVEN_KPIS))
        self.assertEqual(report["observations"], 60)
        self.assertEqual(report["competitions"], ["competition-0", "competition-1"])
        self.assertEqual(report["kpis"]["missing_field_recovery_rate"], 0.6)
        self.assertEqual(report["kpis"]["evidence_verification_rate"], 1.0)
        self.assertEqual(report["kpis"]["requests_per_completed_fixture"], 4.0)
        self.assertEqual(report["kpis"]["completion_latency_seconds"], 30.0)

    def test_default_policy_is_not_activated(self):
        report = build_kpi_report(_runs(), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
        decision = evaluate_activation(report, {"gemini_live": {"scheduled_live_enabled": False, "activation": {}}})
        self.assertFalse(decision["activated"])
        self.assertIn("SCHEDULED_LIVE_DISABLED", decision["reasons"])
        self.assertIn("THRESHOLD_RECORD_MISSING_OR_OUTDATED", decision["reasons"])

    def test_pilot_only_evaluation_is_named(self):
        report = build_kpi_report(_runs(competition_count=1), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
        decision = evaluate_activation(report, _approved_policy(report))
        self.assertIn("PILOT_ONLY_EVALUATION", decision["reasons"])

    def test_insufficient_observations_and_coverage_are_named(self):
        report = build_kpi_report(_runs(count=10), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
        decision = evaluate_activation(report, _approved_policy(report))
        self.assertIn("INSUFFICIENT_OBSERVATIONS", decision["reasons"])

        report = build_kpi_report(
            _runs(verified_fields=1, accepted_fields=6),
            evaluation_period={"start": "2026-11-01", "end": "2026-12-01"},
        )
        decision = evaluate_activation(report, _approved_policy(report))
        self.assertIn("INSUFFICIENT_EVIDENCE_COVERAGE", decision["reasons"])

    def test_unapproved_thresholds_are_named(self):
        report = build_kpi_report(_runs(), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
        decision = evaluate_activation(report, _approved_policy(report, thresholds_status="PENDING"))
        self.assertIn("THRESHOLDS_NOT_APPROVED", decision["reasons"])

    def test_below_threshold_kpi_is_named(self):
        report = build_kpi_report(
            _runs(accepted_fields=2),
            evaluation_period={"start": "2026-11-01", "end": "2026-12-01"},
        )
        decision = evaluate_activation(report, _approved_policy(report))
        self.assertIn("KPI_THRESHOLD_NOT_MET", decision["reasons"])
        self.assertFalse(decision["checks"]["missing_field_recovery_rate"]["passed"])

    def test_fully_approved_record_activates_only_with_matching_evidence(self):
        report = build_kpi_report(_runs(), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
        decision = evaluate_activation(report, _approved_policy(report))
        self.assertTrue(decision["activated"])
        self.assertEqual(decision["reasons"], [])

        tampered = copy.deepcopy(report)
        tampered["counts"]["verified_fields"] = 1
        decision = evaluate_activation(tampered, _approved_policy(report))
        self.assertIn("KPI_REPORT_MISMATCH", decision["reasons"])

        tampered = copy.deepcopy(report)
        tampered["report_sha256"] = "0" * 64
        decision = evaluate_activation(tampered, _approved_policy(report))
        self.assertIn("KPI_REPORT_MISMATCH", decision["reasons"])

    def test_malformed_thresholds_are_named_instead_of_crashing(self):
        report = build_kpi_report(_runs(), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
        policy = _approved_policy(report)
        del policy["gemini_live"]["activation"]["approved_threshold_record"]["thresholds"]["min_observations"]
        decision = evaluate_activation(report, policy)
        self.assertIn("THRESHOLDS_MALFORMED", decision["reasons"])

        for key, value in (("min_observations", float("nan")), ("min_competitions", 2.9)):
            policy = _approved_policy(report)
            policy["gemini_live"]["activation"]["approved_threshold_record"]["thresholds"][key] = value
            decision = evaluate_activation(report, policy)
            self.assertIn("THRESHOLDS_MALFORMED", decision["reasons"])

    def test_competition_criterion_uses_the_approved_minimum(self):
        report = build_kpi_report(
            _runs(competition_count=3),
            evaluation_period={"start": "2026-11-01", "end": "2026-12-01"},
        )
        policy = _approved_policy(report)
        policy["gemini_live"]["activation"]["approved_threshold_record"]["thresholds"]["min_competitions"] = 4
        decision = evaluate_activation(report, policy)
        self.assertFalse(decision["checks"]["competition_coverage_passed"])
        self.assertFalse(
            activation_criteria(report, decision)["successful_evaluation_across_representative_competitions"]
        )

    def test_activation_record_rejects_a_forged_digest(self):
        report = build_kpi_report(_runs(), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
        record = build_activation_record(report, _approved_policy(report))
        forged = {**record, "record_sha256": "0" * 64}
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(CompletionKPIError, "does not match"):
                write_activation_record(forged, Path(directory))

    def test_activation_record_contains_counts_and_is_immutable(self):
        report = build_kpi_report(_runs(), evaluation_period={"start": "2026-11-01", "end": "2026-12-01"})
        policy = _approved_policy(report)
        record = build_activation_record(report, policy)
        self.assertTrue(record["decision"]["activated"])
        self.assertEqual(set(record["criteria"]), set(ACTIVATION_CRITERIA))
        self.assertTrue(all(record["criteria"].values()))
        self.assertEqual(record["report"]["observations"], 60)
        self.assertEqual(record["report"]["counts"]["queued_fields"], 600)
        with tempfile.TemporaryDirectory() as directory:
            path = write_activation_record(record, Path(directory))
            self.assertEqual(write_activation_record(record, Path(directory)), path)
            path.write_text("{}\n", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                write_activation_record(record, Path(directory))


if __name__ == "__main__":
    unittest.main()
