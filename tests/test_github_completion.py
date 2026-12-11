import unittest

from openfooty_agents.coordinator.completion import (
    StaleReviewCheckpointError, is_completion_ready,
)
from openfooty_agents.integrations.github_completion import (
    CompletionReadError, GitHubCompletionEvidenceReader,
)


BASE = "a" * 40
HEAD = "b" * 40
TREE = "c" * 40


class FakeReader(GitHubCompletionEvidenceReader):
    def __init__(self, *, review_sha=HEAD, base_sha=BASE, merge_base_sha=BASE,
                 compare_status="ahead", total_count=2):
        super().__init__("read-only-token")
        self.review_sha = review_sha
        self.base_sha = base_sha
        self.merge_base_sha = merge_base_sha
        self.compare_status = compare_status
        self.total_count = total_count

    def _request(self, path):
        if path.endswith("/pulls/42"):
            return {
                "state": "open", "draft": False, "merged": False,
                "head": {"ref": "agent/feature-branch", "sha": HEAD, "repo": {"full_name": "OpenFooty-Data-Engine/football-prediction-app"}}, "base": {"sha": self.base_sha},
                "user": {"login": "engineering-agent"},
            }
        if path.endswith(f"/git/commits/{HEAD}"):
            return {"tree": {"sha": TREE}, "parents": [{"sha": "d" * 40}]}
        if "/compare/" in path:
            return {
                "status": self.compare_status,
                "merge_base_commit": {"sha": self.merge_base_sha},
            }
        if "/check-runs?" in path:
            return {
                "total_count": self.total_count,
                "check_runs": [
                    {"name": "unit-tests", "head_sha": HEAD, "status": "completed", "conclusion": "success"},
                    {"name": "handoff-action-smoke", "head_sha": HEAD, "status": "completed", "conclusion": "success"},
                ],
            }
        if "/reviews?" in path:
            return [{
                "user": {"login": "auditor-agent"},
                "commit_id": self.review_sha,
                "state": "APPROVED",
                "submitted_at": "2026-12-06T10:00:00Z",
            }]
        raise AssertionError(path)


class GitHubCompletionReaderTests(unittest.TestCase):
    def read(self, reader=None, **kwargs):
        return (reader or FakeReader()).read(
            repository="OpenFooty-Data-Engine/football-prediction-app",
            pull_request=42,
            tested_base_sha=BASE,
            tested_tree_sha=TREE,
            required_checks=("unit-tests", "handoff-action-smoke"),
            auditor_logins=("auditor-agent",),
            **kwargs,
        )

    def test_collects_exact_head_checks_tree_and_independent_review(self):
        evidence = self.read()
        self.assertEqual(evidence.pr_head_sha, HEAD)\n        self.assertEqual(evidence.pr_head_branch, "agent/feature-branch")\n        self.assertEqual(evidence.pr_head_repository, "OpenFooty-Data-Engine/football-prediction-app")
        self.assertEqual(evidence.published_tree_sha, TREE)
        self.assertTrue(is_completion_ready(evidence))

    def test_stale_review_does_not_count(self):
        evidence = self.read(FakeReader(review_sha="d" * 40))
        self.assertFalse(is_completion_ready(evidence))

    def test_wrong_merge_base_or_paginated_checks_fail_closed(self):
        with self.assertRaises(StaleReviewCheckpointError):
            self.read(FakeReader(merge_base_sha="d" * 40))
        with self.assertRaises(StaleReviewCheckpointError):
            self.read(FakeReader(compare_status="diverged"))
        with self.assertRaises(StaleReviewCheckpointError):
            self.read(FakeReader(base_sha="d" * 40))
        with self.assertRaises(CompletionReadError):
            self.read(FakeReader(total_count=101))

    def test_owner_signoff_is_read_from_configured_owner_review(self):
        class OwnerReader(FakeReader):
            def _request(self, path):
                result = super()._request(path)
                if "/reviews?" in path:
                    result.append({
                        "user": {"login": "owner-account"},
                        "commit_id": HEAD,
                        "state": "APPROVED",
                        "submitted_at": "2026-12-06T10:01:00Z",
                    })
                return result
        evidence = self.read(
            OwnerReader(), owner_signoff_required=True,
            owner_logins=("owner-account",),
        )
        self.assertTrue(evidence.owner_signed_off)
        self.assertTrue(is_completion_ready(evidence))

    def test_owner_signoff_missing_blocks(self):
        evidence = self.read(
            FakeReader(), owner_signoff_required=True,
            owner_logins=("owner-account",),
        )
        self.assertFalse(is_completion_ready(evidence))

    def test_rejects_unapproved_repository(self):
        reader = FakeReader()
        with self.assertRaises(ValueError):
            reader.read(
                repository="external/repo", pull_request=42,
                tested_base_sha=BASE, tested_tree_sha=TREE,
                required_checks=("unit-tests",),
                auditor_logins=("auditor-agent",),
            )


if __name__ == "__main__":
    unittest.main()
