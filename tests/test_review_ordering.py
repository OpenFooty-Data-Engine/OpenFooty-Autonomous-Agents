"""An open pull request must be reviewed without waiting for CI or a ledger record."""
from __future__ import annotations

import unittest
from pathlib import Path

from openfooty_agents.coordinator.production_cycle import (
    REVIEW_ORDER_FAILURE_STATUSES,
    _order_open_pull_request_reviews,
)

POLICY = Path(__file__).resolve().parents[1] / "config" / "merge_policy.json"
REPOSITORY = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
HEAD = "a" * 40


class FakeAPI:
    """Serves pull-request listings and snapshots; records nothing else."""

    def __init__(self, pulls):
        self.pulls = pulls
        self.reads = []

    def pages(self, path):
        # The policy lists two repositories; answer only for the one under test
        # so a single call per pull request can be asserted.
        if path.endswith("/pulls?state=open&per_page=100"):
            return [{"number": number} for number in self.pulls] if REPOSITORY in path else []
        return []

    def get(self, path):
        self.reads.append(path)
        number = int(path.rsplit("/", 1)[1])
        return self.pulls[number]


def pull(state="open", draft=False, base="main", merged=False, head=HEAD):
    return {
        "number": 1, "state": state, "draft": draft, "merged": merged,
        "head": {"sha": head}, "base": {"ref": base},
        "user": {"login": "jacksonader003-ship-it"},
    }


def order(pulls, audit):
    return _order_open_pull_request_reviews(
        FakeAPI(pulls), FakeAPI({}), POLICY,
        expected_auditor_login="CyGhJa002", audit=audit,
    )


class ReviewOrderingTests(unittest.TestCase):
    def test_an_open_pull_request_is_reviewed_without_any_check_evidence(self):
        # The snapshot carries no check state at all: review must not wait for it.
        calls = []

        def audit(api, auditor_api, repository, number, policy, **kwargs):
            calls.append((repository, number, kwargs["expected_auditor_login"]))
            return {"status": "submitted", "decision": "approved",
                    "body_bytes": 240, "stored_body_bytes": 240,
                    "stored_body_empty": False, "providers": ["cloudflare"],
                    "finding_count": 0}

        results = order({1: pull()}, audit)
        self.assertEqual(calls, [(REPOSITORY, 1, "CyGhJa002")])
        self.assertEqual(results[0]["status"], "review_ordered")
        self.assertEqual(results[0]["head_sha"], HEAD)
        self.assertEqual(results[0]["stored_body_bytes"], 240)

    def test_an_exact_head_review_is_not_duplicated(self):
        calls = []

        def audit(*args, **kwargs):
            calls.append(1)
            return {"status": "already_reviewed", "decision": "approved"}

        results = order({1: pull()}, audit)
        self.assertEqual(len(calls), 1)
        self.assertEqual(results[0]["status"], "already_reviewed")

    def test_a_draft_is_not_sent_to_the_reviewer(self):
        calls = []

        def audit(*args, **kwargs):
            calls.append(1)
            return {"status": "submitted", "stored_body_empty": False}

        results = order({1: pull(draft=True)}, audit)
        self.assertEqual(calls, [])
        self.assertEqual(results[0]["status"], "draft_not_reviewable")

    def test_a_pull_request_against_another_base_is_not_reviewed(self):
        calls = []

        def audit(*args, **kwargs):
            calls.append(1)
            return {"status": "submitted", "stored_body_empty": False}

        results = order({1: pull(base="release")}, audit)
        self.assertEqual(calls, [])
        self.assertEqual(results[0]["status"], "waiting_for_allowed_base_branch")
        self.assertEqual(results[0]["base_branch"], "release")

    def test_a_closed_pull_request_is_not_reviewed(self):
        def audit(*args, **kwargs):
            raise AssertionError("a closed pull request must not be reviewed")

        results = order({1: pull(state="closed")}, audit)
        self.assertEqual(results[0]["status"], "not_open")

    def test_an_approval_with_an_empty_body_is_a_failure(self):
        # GitHub stored nothing, so the approval states nothing.
        def audit(*args, **kwargs):
            return {"status": "submitted", "decision": "approved",
                    "body_bytes": 240, "stored_body_bytes": 0,
                    "stored_body_empty": True, "providers": ["cloudflare"]}

        results = order({1: pull()}, audit)
        self.assertEqual(results[0]["status"], "empty_body_approval")
        self.assertIn(results[0]["status"], REVIEW_ORDER_FAILURE_STATUSES)
        # The sent size is kept so the next run can tell which side dropped it.
        self.assertEqual(results[0]["body_bytes"], 240)

    def test_a_provider_cooldown_is_reported_rather_than_swallowed(self):
        def audit(*args, **kwargs):
            raise ValueError("auditor_provider_unavailable_gemini_cooldown")

        results = order({1: pull()}, audit)
        self.assertEqual(results[0]["status"], "review_not_ordered")
        self.assertEqual(results[0]["reason"], "auditor_provider_unavailable_gemini_cooldown")
        self.assertIn(results[0]["status"], REVIEW_ORDER_FAILURE_STATUSES)

    def test_one_unreadable_pull_request_does_not_stop_the_others(self):
        def audit(api, auditor_api, repository, number, policy, **kwargs):
            return {"status": "submitted", "stored_body_empty": False, "body_bytes": 10}

        class Flaky(FakeAPI):
            def get(self, path):
                if path.endswith("/2"):
                    raise RuntimeError("github_api_http_502")
                return super().get(path)

        pulls = {1: pull(), 2: pull(), 3: pull()}
        results = _order_open_pull_request_reviews(
            Flaky(pulls), FakeAPI({}), POLICY,
            expected_auditor_login="CyGhJa002", audit=audit,
        )
        statuses = {item["pull_request"]: item["status"] for item in results}
        self.assertEqual(statuses[2], "pull_request_unavailable")
        self.assertEqual(statuses[1], "review_ordered")
        self.assertEqual(statuses[3], "review_ordered")


if __name__ == "__main__":
    unittest.main()


class ReviewOrderingCriteriaTests(unittest.TestCase):
    """The scheduled review path judges the change against its task."""

    def test_the_producing_task_criteria_reach_the_auditor(self):
        seen = {}

        def audit(api, auditor_api, repository, number, policy, **kwargs):
            seen["criteria"] = kwargs["acceptance_criteria"]
            return {"status": "submitted", "decision": "approved",
                    "body_bytes": 240, "stored_body_bytes": 240,
                    "stored_body_empty": False, "providers": ["cloudflare"],
                    "finding_count": 0}

        _order_open_pull_request_reviews(
            FakeAPI({1: pull()}), FakeAPI({}), POLICY,
            expected_auditor_login="CyGhJa002", audit=audit,
            criteria_by_pull_request={(REPOSITORY, 1): ("a named test exists",)},
        )
        self.assertEqual(seen["criteria"], ("a named test exists",))

    def test_a_pull_request_without_a_producing_task_gets_no_criteria(self):
        seen = {}

        def audit(api, auditor_api, repository, number, policy, **kwargs):
            seen["criteria"] = kwargs["acceptance_criteria"]
            return {"status": "submitted", "decision": "approved",
                    "body_bytes": 240, "stored_body_bytes": 240,
                    "stored_body_empty": False, "providers": ["cloudflare"],
                    "finding_count": 0}

        _order_open_pull_request_reviews(
            FakeAPI({1: pull()}), FakeAPI({}), POLICY,
            expected_auditor_login="CyGhJa002", audit=audit,
        )
        self.assertEqual(seen["criteria"], ())


class LineageAPI(FakeAPI):
    """Serves pull requests plus the commit lineage the behind-head guard reads."""

    def __init__(self, pulls, lineage):
        super().__init__(pulls)
        self.lineage = lineage

    def pages(self, path):
        if "/commits" in path:
            return self.lineage
        return super().pages(path)


def commits(base_sha, head=HEAD):
    return [{"sha": head, "parents": [{"sha": base_sha}]}]


class BehindHeadReviewTests(unittest.TestCase):
    """A review must not record a base the head does not contain."""

    def audit_calls(self):
        calls = []

        def audit(api, auditor_api, repository, number, policy, **kwargs):
            calls.append(number)
            return {"status": "submitted", "decision": "approved",
                    "body_bytes": 240, "stored_body_bytes": 240,
                    "stored_body_empty": False, "providers": ["cloudflare"],
                    "finding_count": 0}

        return calls, audit

    def test_a_head_behind_the_base_is_left_for_the_branch_update(self):
        calls, audit = self.audit_calls()
        ahead = "b" * 40
        pr = {**pull(), "base": {"ref": "main", "sha": ahead}}
        results = _order_open_pull_request_reviews(
            LineageAPI({1: pr}, commits("c" * 40)), FakeAPI({}), POLICY,
            expected_auditor_login="CyGhJa002", audit=audit,
        )
        self.assertEqual(calls, [])
        self.assertEqual(results[0]["status"], "waiting_for_current_base")

    def test_a_head_on_the_current_base_is_reviewed(self):
        calls, audit = self.audit_calls()
        ahead = "b" * 40
        pr = {**pull(), "base": {"ref": "main", "sha": ahead}}
        results = _order_open_pull_request_reviews(
            LineageAPI({1: pr}, commits(ahead)), FakeAPI({}), POLICY,
            expected_auditor_login="CyGhJa002", audit=audit,
        )
        self.assertEqual(calls, [1])
        self.assertEqual(results[0]["status"], "review_ordered")

    def test_unreadable_lineage_does_not_stop_the_review(self):
        calls, audit = self.audit_calls()
        ahead = "b" * 40
        pr = {**pull(), "base": {"ref": "main", "sha": ahead}}
        for lineage in ([], [{"sha": "d" * 40, "parents": [{"sha": "c" * 40}]}],
                        [{"sha": HEAD, "parents": []}]):
            with self.subTest(lineage=lineage):
                calls.clear()
                results = _order_open_pull_request_reviews(
                    LineageAPI({1: pr}, lineage), FakeAPI({}), POLICY,
                    expected_auditor_login="CyGhJa002", audit=audit,
                )
                self.assertEqual(calls, [1])
                self.assertEqual(results[0]["status"], "review_ordered")
