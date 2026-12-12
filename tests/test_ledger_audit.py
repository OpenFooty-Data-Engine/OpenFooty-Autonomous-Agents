"""A failure count must separate housekeeping from engineering defects."""
import unittest

from openfooty_agents.coordinator.ledger_audit import (
    ABANDONED_PR, INFRASTRUCTURE, ISOLATED_TESTS, MODEL_CONTRACT,
    SANDBOX_ACCEPTANCE, UNCLASSIFIED, audit_ledger, classify,
)


def task(task_id, role, status, reason="", attempts=0):
    return {
        "task_id": task_id, "role": role, "status": status,
        "last_error": reason, "attempts": attempts,
    }


class ClassifyTests(unittest.TestCase):
    def test_specific_reasons_win_over_broad_ones(self):
        self.assertEqual(
            classify("Published pull request was closed without merge"), ABANDONED_PR)
        self.assertEqual(
            classify("Model proposal rejected by patch contract: Model response must be one JSON object"),
            MODEL_CONTRACT,
        )
        self.assertEqual(
            classify("Patch did not satisfy the deterministic sandbox acceptance criteria after bounded repair attempts"),
            SANDBOX_ACCEPTANCE,
        )
        self.assertEqual(
            classify("Isolated patch validation or trusted tests did not pass"), ISOLATED_TESTS)
        self.assertEqual(classify("Executor failed (invalid_output)"), MODEL_CONTRACT)
        self.assertEqual(classify("Executor failed (transient provider outage)"), INFRASTRUCTURE)

    def test_unknown_reason_is_unclassified_rather_than_guessed(self):
        self.assertEqual(classify("something new happened"), UNCLASSIFIED)
        self.assertEqual(classify(""), UNCLASSIFIED)


class AuditTests(unittest.TestCase):
    def snapshot(self):
        return {"tasks": [
            task("issue-1", "engineering", "failed",
                 "Model proposal rejected by patch contract: Model response must be one JSON object", 3),
            task("issue-2", "engineering", "failed",
                 "Isolated patch validation or trusted tests did not pass", 3),
            task("issue-3", "engineering", "failed",
                 "Published pull request was closed without merge"),
            task("external-pr-review-1", "evidence_review", "failed",
                 "Published pull request was closed without merge"),
            task("issue-4", "engineering", "completed"),
            task("issue-5", "engineering", "queued"),
        ]}

    def test_counts_split_by_status_and_category(self):
        report = audit_ledger(self.snapshot())
        self.assertEqual(report.total, 6)
        self.assertEqual(report.by_status["failed"], 4)
        self.assertEqual(report.by_category[ABANDONED_PR], 2)
        self.assertEqual(report.by_category[MODEL_CONTRACT], 1)

    def test_engineering_failures_exclude_housekeeping_and_review_records(self):
        report = audit_ledger(self.snapshot())
        ids = {record.task_id for record in report.engineering_failures()}
        self.assertEqual(ids, {"issue-1", "issue-2"})

    def test_role_breakdown_keeps_review_records_separate(self):
        report = audit_ledger(self.snapshot())
        self.assertEqual(
            report.by_role_category["evidence_review"], {ABANDONED_PR: 1})
        self.assertEqual(report.by_role_category["engineering"][ABANDONED_PR], 1)

    def test_report_is_counts_only(self):
        summary = audit_ledger(self.snapshot()).as_dict()
        self.assertEqual(
            set(summary),
            {"total", "by_status", "by_category", "by_role_category", "engineering_failures"},
        )
        self.assertNotIn("Model response", str(summary))

    def test_malformed_snapshot_yields_an_empty_report(self):
        for snapshot in ({}, {"tasks": None}, {"tasks": [None, "x"]}):
            report = audit_ledger(snapshot)
            self.assertEqual(report.total, 0)
            self.assertEqual(report.by_category, {})


if __name__ == "__main__":
    unittest.main()


class NewFailureCauseTests(unittest.TestCase):
    """A failure with no category hides the reason it happened."""

    def test_closed_repair_target_is_classified(self):
        from openfooty_agents.coordinator.ledger_audit import CLOSED_REPAIR, classify
        self.assertEqual(
            classify("Reviewed pull request is closed; a repair cannot be published"),
            CLOSED_REPAIR,
        )

    def test_weakened_test_coverage_is_classified(self):
        from openfooty_agents.coordinator.ledger_audit import WEAKENED_TESTS, classify
        self.assertEqual(
            classify("Patch weakens test coverage (tautological_assertion)"),
            WEAKENED_TESTS,
        )
