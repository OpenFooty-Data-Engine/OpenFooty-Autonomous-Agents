"""Terminal failures carry a class, so a failure count becomes a diagnosis."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import unittest

from openfooty_agents.coordinator import ledger_audit, review
from openfooty_agents.coordinator.failures import (
    BASE_MOVED, EVIDENCE_STALE, FAILURE_CLASSES, LEASE_EXPIRED,
    PULL_REQUEST_CLOSED, category_for, validate_failure_class,
)
from openfooty_agents.coordinator.ledger import (
    LedgerSnapshot, TaskClaim, decode_snapshot, encode_snapshot, finish_task,
    recover_expired_claims,
)
from openfooty_agents.coordinator.review import (
    ReviewCheckpoint, _settle_blocked_review, encode_review_checkpoint,
)
from openfooty_agents.coordinator.scheduler import TaskStatus, apply_failure
from openfooty_agents.contracts.role_contract import Role
from openfooty_agents.coordinator.intake import parse_task_definition
from openfooty_agents.providers.routing import FailureKind
from openfooty_agents.coordinator.completion import StaleReviewCheckpointError

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
REPOSITORY = "OpenFooty-Data-Engine/football-prediction-app"
BASE = "a" * 40
TREE = "b" * 40
HEAD = "c" * 40


def task(task_id: str = "issue-901"):
    return parse_task_definition(json.dumps({
        "task_id": task_id,
        "repository": REPOSITORY,
        "title": "Repair the failing parser",
        "priority": 1,
        "work_items": [{
            "item_id": "parser",
            "title": "Fix parser",
            "paths": ["src/parser.py"],
            "acceptance_criteria": ["Parser tests pass"],
        }],
        "acceptance_criteria": ["No regression"],
    }))


def checkpoint() -> ReviewCheckpoint:
    return ReviewCheckpoint(
        repository=REPOSITORY, pull_request=42,
        tested_base_sha=BASE, tested_tree_sha=TREE,
        required_checks=("Python 3.11 checks",), auditor_logins=("CyGhJa002",),
    )


class FailureVocabularyTests(unittest.TestCase):
    def test_every_provider_failure_kind_is_a_class(self):
        for kind in FailureKind:
            self.assertIn(kind.value, FAILURE_CLASSES)

    def test_coordinator_classes_are_known(self):
        for name in (PULL_REQUEST_CLOSED, BASE_MOVED, EVIDENCE_STALE, LEASE_EXPIRED):
            self.assertEqual(validate_failure_class(name), name)

    def test_unknown_or_non_string_classes_are_rejected(self):
        for value in ("made_up", "EVIDENCE_STALE", 1, object()):
            with self.assertRaises(ValueError):
                validate_failure_class(value)

    def test_empty_class_is_allowed_for_legacy_records(self):
        self.assertEqual(validate_failure_class(""), "")

    def test_every_stored_class_maps_to_a_category(self):
        for name in (PULL_REQUEST_CLOSED, BASE_MOVED, EVIDENCE_STALE, LEASE_EXPIRED):
            self.assertIsNotNone(category_for(name))

    def test_unknown_class_defers_to_reason_text(self):
        self.assertIsNone(category_for("unknown"))
        self.assertIsNone(category_for(None))


class ApplyFailureClassTests(unittest.TestCase):
    def test_transient_failure_records_its_class(self):
        failed = apply_failure(task(), FailureKind.TRANSIENT, "gateway timeout")
        self.assertEqual(failed.failure_class, "transient")
        self.assertIs(failed.status, TaskStatus.QUEUED)

    def test_exhausted_invalid_output_is_terminal_with_its_class(self):
        current = task()
        for _ in range(current.max_attempts):
            current = apply_failure(current, FailureKind.INVALID_OUTPUT, "not json")
        self.assertIs(current.status, TaskStatus.FAILED)
        self.assertEqual(current.failure_class, "invalid_output")

    def test_quota_exhaustion_blocks_and_keeps_the_class(self):
        blocked = apply_failure(task(), FailureKind.QUOTA_EXHAUSTED, "daily quota")
        self.assertIs(blocked.status, TaskStatus.BLOCKED)
        self.assertEqual(blocked.failure_class, "quota_exhausted")

    def test_cooldown_does_not_invent_a_class(self):
        queued = apply_failure(task(), FailureKind.COOLDOWN, "cooling down")
        self.assertIs(queued.status, TaskStatus.QUEUED)
        self.assertEqual(queued.failure_class, "")

    def test_a_coordinator_class_can_override_the_attempt_kind(self):
        settled = apply_failure(
            task(), FailureKind.INVALID_OUTPUT, "PR #42 was closed without merge",
            failure_class=PULL_REQUEST_CLOSED,
        )
        self.assertEqual(settled.failure_class, PULL_REQUEST_CLOSED)

    def test_an_unusable_override_is_rejected(self):
        with self.assertRaises(ValueError):
            apply_failure(task(), FailureKind.TRANSIENT, "x", failure_class="nonsense")


class LedgerClassTests(unittest.TestCase):
    def test_class_survives_encode_and_decode(self):
        original = apply_failure(task(), FailureKind.QUOTA_EXHAUSTED, "daily quota")
        restored = decode_snapshot(encode_snapshot(LedgerSnapshot((original,)))).tasks[0]
        self.assertEqual(restored.failure_class, "quota_exhausted")

    def test_a_ledger_without_the_field_decodes_to_an_empty_class(self):
        payload = json.loads(encode_snapshot(LedgerSnapshot((task(),))))
        payload["tasks"][0].pop("failure_class")
        restored = decode_snapshot(json.dumps(payload)).tasks[0]
        self.assertEqual(restored.failure_class, "")

    def test_an_expired_lease_records_the_lease_class(self):
        running = task()
        from dataclasses import replace
        running = replace(
            running, status=TaskStatus.RUNNING, owner="worker",
            reconnaissance_sha="d" * 64, reconnaissance_base_sha=BASE,
        )
        claim = TaskClaim(
            task_id=running.task_id, owner="worker",
            claimed_at=(NOW - timedelta(minutes=40)).isoformat(),
            expires_at=(NOW - timedelta(minutes=10)).isoformat(),
        )
        recovered = recover_expired_claims(LedgerSnapshot((running,), (claim,)), NOW)
        self.assertEqual(recovered.tasks[0].failure_class, LEASE_EXPIRED)

    def test_finish_task_records_and_clears_the_class(self):
        from dataclasses import replace
        running = replace(
            task(), status=TaskStatus.RUNNING, owner="worker",
            reconnaissance_sha="d" * 64, reconnaissance_base_sha=BASE,
        )
        claim = TaskClaim(
            task_id=running.task_id, owner="worker",
            claimed_at=NOW.isoformat(),
            expires_at=(NOW + timedelta(minutes=30)).isoformat(),
        )
        snapshot = LedgerSnapshot((running,), (claim,))
        failed = finish_task(
            snapshot, running.task_id, "worker", NOW, success=False,
            error="Executor failed", failure_class="invalid_output",
        )
        self.assertEqual(failed.tasks[0].failure_class, "invalid_output")
        completed = finish_task(
            snapshot, running.task_id, "worker", NOW, success=True,
        )
        self.assertEqual(completed.tasks[0].failure_class, "")


class ReviewSettlementClassTests(unittest.TestCase):
    class _ClosedReader:
        def merge_state(self, **_kwargs):
            return "closed"

        def read(self, **_kwargs):
            raise AssertionError("a closed pull request needs no evidence read")

    class _MovedBaseReader:
        def merge_state(self, **_kwargs):
            return "merged"

        def read(self, **_kwargs):
            raise StaleReviewCheckpointError("base moved")

    def _review_task(self):
        from dataclasses import replace
        return replace(
            task("external-pr-review-42"), role=Role.EVIDENCE_REVIEW.value,
            status=TaskStatus.BLOCKED,
            checkpoint=encode_review_checkpoint(checkpoint()),
        )

    def test_a_closed_pull_request_settles_as_closed(self):
        settled = _settle_blocked_review(self._review_task(), self._ClosedReader())
        # A closed pull request consumes one bounded attempt and clears the
        # checkpoint so the task can be scanned again; the diagnosis is still
        # the closure, not the attempt kind.
        self.assertIs(settled.status, TaskStatus.QUEUED)
        self.assertEqual(settled.attempts, 1)
        self.assertEqual(settled.checkpoint, "")
        self.assertEqual(settled.failure_class, PULL_REQUEST_CLOSED)

    def test_a_closed_pull_request_is_terminal_once_attempts_are_exhausted(self):
        from dataclasses import replace
        exhausted = replace(self._review_task(), attempts=2, max_attempts=3)
        settled = _settle_blocked_review(exhausted, self._ClosedReader())
        self.assertIs(settled.status, TaskStatus.FAILED)
        self.assertEqual(settled.failure_class, PULL_REQUEST_CLOSED)

    def test_a_lost_descent_proof_settles_as_base_moved(self):
        settled = _settle_blocked_review(self._review_task(), self._MovedBaseReader())
        self.assertIs(settled.status, TaskStatus.FAILED)
        self.assertEqual(settled.failure_class, BASE_MOVED)

    def test_review_source_only_names_known_classes(self):
        import pathlib
        import re
        source = pathlib.Path(review.__file__).read_text()
        named = set(re.findall(r"failure_class=(?:[\w_]+, )?([A-Z_]+)\b", source))
        self.assertTrue(named, "the review module should name its failure classes")
        self.assertTrue(named <= {"BASE_MOVED", "EVIDENCE_STALE", "PULL_REQUEST_CLOSED"})


class LedgerAuditDiagnosisTests(unittest.TestCase):
    def _report(self, **task_fields):
        return ledger_audit.audit_ledger({"tasks": [{
            "task_id": "t", "role": "evidence_review", "attempts": 0,
            "status": "failed", **task_fields,
        }]})

    def test_the_live_evidence_failures_are_no_longer_unclassified(self):
        unproven = self._report(
            last_error="Merged pull request lacks valid exact-head completion evidence; "
                       "operator reconciliation required",
        )
        moved = self._report(
            last_error="Merged pull request does not descend from the tested base; "
                       "completion could not be verified",
        )
        self.assertEqual(dict(unproven.by_category), {ledger_audit.EVIDENCE_UNPROVEN: 1})
        self.assertEqual(dict(moved.by_category), {ledger_audit.BASE_DESCENT_MISMATCH: 1})

    def test_a_stored_class_wins_over_the_reason_text(self):
        report = self._report(last_error="Executor failed (invalid_output)", failure_class=BASE_MOVED)
        self.assertEqual(dict(report.by_category), {ledger_audit.BASE_DESCENT_MISMATCH: 1})

    def test_a_legacy_record_still_classifies_by_reason(self):
        report = self._report(last_error="Executor failed (invalid_output)")
        self.assertEqual(dict(report.by_category), {ledger_audit.MODEL_CONTRACT: 1})

    def test_unrelated_prose_stays_unclassified(self):
        report = self._report(last_error="something nobody anticipated")
        self.assertEqual(dict(report.by_category), {ledger_audit.UNCLASSIFIED: 1})


if __name__ == "__main__":
    unittest.main()
