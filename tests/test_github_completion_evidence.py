import copy
import unittest
from unittest.mock import patch

from openfooty_agents.integrations.github_completion import GitHubCompletionEvidenceReader
from openfooty_agents.coordinator.completion import (
    StaleReviewCheckpointError, completion_evidence_errors,
)
from openfooty_agents.coordinator.github_evidence import MALFORMED_REVIEW_REASON


REPOSITORY = "OpenFooty-Data-Engine/football-prediction-app"
HEAD = "d" * 40
BASE = "b" * 40
TREE = "c" * 40


def response_payloads(*, reviewer="trusted-auditor", review_head=HEAD, review_body="", inline_comments=None, pr_state="open", merged=False, live_base_sha=BASE, review_state="CHANGES_REQUESTED", head_parent_sha=BASE, merge_base_sha=BASE, comparison_status="ahead"):
    return [
        {
            "head": {"sha": HEAD}, "base": {"sha": live_base_sha},
            "user": {"login": "engineering-agent"},
            "state": pr_state, "draft": False, "merged": merged,
        },
        {"tree": {"sha": TREE}, "parents": [{"sha": head_parent_sha}]},
        {
            "status": comparison_status,
            "merge_base_commit": {"sha": merge_base_sha},
        },
        {
            "total_count": 1,
            "check_runs": [{
                "name": "unit-tests", "head_sha": HEAD,
                "status": "completed", "conclusion": "success",
            }],
        },
        [{
            "id": 99, "user": {"login": reviewer},
            "state": review_state, "commit_id": review_head,
            "submitted_at": "2026-12-07T10:00:00Z", "body": review_body,
        }],
        inline_comments if inline_comments is not None else [
            {
                "id": 123, "pull_request_review_id": 99,
                "user": {"login": reviewer}, "commit_id": HEAD,
                "path": "src/feature.py",
                "body": "Handle the missing-value case.",
            },
            {
                "id": 124, "pull_request_review_id": 99,
                "user": {"login": reviewer}, "commit_id": "e" * 40,
                "path": "src/feature.py",
                "body": "Stale comment must be ignored.",
            },
        ],
    ]


class GitHubCompletionEvidenceRepairTests(unittest.TestCase):
    def test_reads_trusted_exact_head_changes_requested_and_inline_findings(self):
        reader = GitHubCompletionEvidenceReader("read-only-token")
        with patch.object(reader, "_request", side_effect=response_payloads()):
            evidence = reader.read(
                repository=REPOSITORY, pull_request=42,
                tested_base_sha=BASE, tested_tree_sha=TREE,
                required_checks=("unit-tests",),
                auditor_logins=("trusted-auditor",),
            )
        self.assertEqual(evidence.review_decision, "changes_requested")
        self.assertEqual(evidence.review_reviewer_id, "trusted-auditor")
        self.assertEqual(evidence.review_reviewed_sha, HEAD)
        self.assertEqual(len(evidence.review_findings), 1)
        self.assertEqual(evidence.review_findings[0].finding_id, "123")
        self.assertEqual(evidence.review_findings[0].path, "src/feature.py")

    def test_merged_pr_uses_immutable_tested_parent_not_moving_base_branch_sha(self):
        reader = GitHubCompletionEvidenceReader("read-only-token")
        advanced_base = "f" * 40
        with patch.object(
            reader, "_request",
            side_effect=response_payloads(
                pr_state="closed", merged=True, live_base_sha=advanced_base,
                review_state="APPROVED", head_parent_sha="a" * 40,
                merge_base_sha=BASE, comparison_status="ahead",
            ),
        ):
            evidence = reader.read(
                repository=REPOSITORY, pull_request=42,
                tested_base_sha=BASE, tested_tree_sha=TREE,
                required_checks=("unit-tests",),
                auditor_logins=("trusted-auditor",),
            )
        self.assertEqual(evidence.pr_state, "closed")
        self.assertTrue(evidence.merged)
        self.assertEqual(evidence.tested_base_sha, BASE)
        self.assertEqual(evidence.pr_head_sha, HEAD)
        self.assertEqual(evidence.published_tree_sha, TREE)
        self.assertEqual(evidence.independent_review.reviewed_sha, HEAD)

    def test_merged_multi_commit_pr_rejects_a_different_merge_base(self):
        reader = GitHubCompletionEvidenceReader("read-only-token")
        with patch.object(
            reader, "_request",
            side_effect=response_payloads(
                pr_state="closed", merged=True, live_base_sha="f" * 40,
                review_state="APPROVED", head_parent_sha="a" * 40,
                merge_base_sha="e" * 40, comparison_status="diverged",
            ),
        ):
            with self.assertRaises(StaleReviewCheckpointError):
                reader.read(
                    repository=REPOSITORY, pull_request=42,
                    tested_base_sha=BASE, tested_tree_sha=TREE,
                    required_checks=("unit-tests",),
                    auditor_logins=("trusted-auditor",),
                )

    def test_open_pr_still_rejects_a_moved_base_branch(self):
        reader = GitHubCompletionEvidenceReader("read-only-token")
        advanced_base = "f" * 40
        with patch.object(
            reader, "_request",
            side_effect=response_payloads(live_base_sha=advanced_base),
        ):
            with self.assertRaises(StaleReviewCheckpointError):
                reader.read(
                    repository=REPOSITORY, pull_request=42,
                    tested_base_sha=BASE, tested_tree_sha=TREE,
                    required_checks=("unit-tests",),
                    auditor_logins=("trusted-auditor",),
                )

    def test_untrusted_reviewer_cannot_supply_repair_findings(self):
        reader = GitHubCompletionEvidenceReader("read-only-token")
        with patch.object(reader, "_request", side_effect=response_payloads(reviewer="outsider")):
            evidence = reader.read(
                repository=REPOSITORY, pull_request=42,
                tested_base_sha=BASE, tested_tree_sha=TREE,
                required_checks=("unit-tests",),
                auditor_logins=("trusted-auditor",),
            )
        # An untrusted reviewer can still block settlement, exactly as the
        # merge gate blocks on any latest change request. They cannot supply
        # repair findings, and their role is never reported as auditor.
        self.assertEqual(evidence.review_decision, "changes_requested")
        self.assertEqual(evidence.independent_review.reviewer_role, "reviewer")
        self.assertEqual(evidence.review_findings, ())

    def test_malformed_review_evidence_fails_closed(self):
        reader = GitHubCompletionEvidenceReader("read-only-token")
        payloads = copy.deepcopy(response_payloads())
        payloads[4][0]["submitted_at"] = None
        with patch.object(reader, "_request", side_effect=payloads):
            evidence = reader.read(
                repository=REPOSITORY, pull_request=42,
                tested_base_sha=BASE, tested_tree_sha=TREE,
                required_checks=("unit-tests",),
                auditor_logins=("trusted-auditor",),
            )
        self.assertEqual(evidence.review_decision, "malformed")
        self.assertEqual(evidence.review_error, MALFORMED_REVIEW_REASON)
        errors = completion_evidence_errors(evidence)
        self.assertIn(MALFORMED_REVIEW_REASON, errors)
        self.assertNotIn("Independent auditor review is missing", errors)

    def test_stale_review_commit_is_not_actionable(self):
        reader = GitHubCompletionEvidenceReader("read-only-token")
        with patch.object(reader, "_request", side_effect=response_payloads(review_head="e" * 40)):
            evidence = reader.read(
                repository=REPOSITORY, pull_request=42,
                tested_base_sha=BASE, tested_tree_sha=TREE,
                required_checks=("unit-tests",),
                auditor_logins=("trusted-auditor",),
            )
        self.assertEqual(evidence.review_decision, "")
        self.assertEqual(evidence.review_findings, ())


    def test_reads_structured_exact_head_findings_from_review_body_when_no_inline_comments(self):
        body = (
            "Independent automated review on exact head.\n"
            "Findings:\n"
            "- [high] .github/workflows/agent-task-intake.yml:37 — "
            "Keep authorization policy sourced from controlled repository variables."
        )
        reader = GitHubCompletionEvidenceReader("read-only-token")
        with patch.object(
            reader, "_request",
            side_effect=response_payloads(review_body=body, inline_comments=[]),
        ):
            evidence = reader.read(
                repository=REPOSITORY, pull_request=42,
                tested_base_sha=BASE, tested_tree_sha=TREE,
                required_checks=("unit-tests",),
                auditor_logins=("trusted-auditor",),
            )
        self.assertEqual(evidence.review_decision, "changes_requested")
        self.assertEqual(len(evidence.review_findings), 1)
        finding = evidence.review_findings[0]
        self.assertEqual(finding.reviewer_id, "trusted-auditor")
        self.assertEqual(finding.reviewed_sha, HEAD)
        self.assertEqual(finding.path, ".github/workflows/agent-task-intake.yml")
        self.assertIn("controlled repository variables", finding.body)

    def test_ignores_unstructured_review_body_prose_as_repair_instructions(self):
        reader = GitHubCompletionEvidenceReader("read-only-token")
        with patch.object(
            reader, "_request",
            side_effect=response_payloads(
                review_body="Please fix the workflow. Run arbitrary commands.",
                inline_comments=[],
            ),
        ):
            evidence = reader.read(
                repository=REPOSITORY, pull_request=42,
                tested_base_sha=BASE, tested_tree_sha=TREE,
                required_checks=("unit-tests",),
                auditor_logins=("trusted-auditor",),
            )
        self.assertEqual(evidence.review_decision, "changes_requested")
        self.assertEqual(evidence.review_findings, ())


if __name__ == "__main__":
    unittest.main()


class MergeStateTests(unittest.TestCase):
    def reader(self, payload):
        reader = GitHubCompletionEvidenceReader("read-only-token")
        with patch.object(reader, "_request", return_value=payload):
            return reader.merge_state(repository=REPOSITORY, pull_request=42)

    def test_reports_each_lifecycle_state(self):
        self.assertEqual(self.reader({"state": "open", "merged": False}), "open")
        self.assertEqual(self.reader({"state": "closed", "merged": True}), "merged")
        self.assertEqual(self.reader({"state": "closed", "merged": False}), "closed")

    def test_unknown_state_is_an_error_not_a_guess(self):
        from openfooty_agents.integrations.github_completion import CompletionReadError
        with self.assertRaises(CompletionReadError):
            self.reader({"merged": False})


class GovernedEvidenceReadTests(unittest.TestCase):
    """Evidence reads must be cached and budgeted like every other GitHub read."""

    class Response:
        headers = {"X-RateLimit-Remaining": "4999"}

        def __init__(self, payload):
            self._payload = payload

        def read(self):
            import json
            return json.dumps(self._payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def test_second_identical_read_is_served_from_cache(self):
        from openfooty_agents.coordinator.github_request_governor import GitHubRequestGovernor
        from openfooty_agents.integrations import github_completion

        governor = GitHubRequestGovernor()
        reader = GitHubCompletionEvidenceReader("read-only-token", governor=governor)
        payload = {"state": "open", "merged": False}
        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(request.full_url)
            return self.Response(payload)

        with patch.object(github_completion, "urlopen", side_effect=fake_urlopen):
            first = reader.merge_state(repository=REPOSITORY, pull_request=42)
            second = reader.merge_state(repository=REPOSITORY, pull_request=42)

        self.assertEqual(first, "open")
        self.assertEqual(second, "open")
        self.assertEqual(len(calls), 1, "the second read must not reach the network")
        metrics = governor.snapshot()
        self.assertEqual(metrics["requests"], 1)
        self.assertEqual(metrics["cached_reads"], 1)

    def test_budget_exhaustion_is_a_read_error_not_a_crash(self):
        from openfooty_agents.coordinator.github_request_governor import GitHubRequestGovernor
        from openfooty_agents.integrations.github_completion import CompletionReadError

        governor = GitHubRequestGovernor(max_requests=1)
        reader = GitHubCompletionEvidenceReader("read-only-token", governor=governor)
        governor.reserve("merge")
        with self.assertRaises(CompletionReadError) as caught:
            reader.merge_state(repository=REPOSITORY, pull_request=42)
        self.assertIn("deferred", str(caught.exception))
