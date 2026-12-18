"""Both evidence gates must read the same facts about the same head.

The completion gate decides whether a review record may settle. The merge gate
decides whether the pull request may land. They are deliberately separate
implementations with separate credentials, so the way to keep them honest is to
feed both the same GitHub payloads and assert they agree on every fact they
share.
"""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from openfooty_agents.coordinator.github_merge_runtime import (
    GitHubAPI, collect_evidence, load_policy as load_merge_policy,
)
from openfooty_agents.coordinator.merge_gate import evaluate_merge
from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
from openfooty_agents.coordinator.ledger import LedgerSnapshot
from openfooty_agents.coordinator.scheduler import Task, TaskStatus
from openfooty_agents.integrations.github_completion import GitHubCompletionEvidenceReader

REPOSITORY = "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"
OWNER, NAME = REPOSITORY.split("/", 1)
BASE = "1" * 40
HEAD = "2" * 40
TREE = "3" * 40
REVIEWER = "trusted-auditor"
AUTHOR = "agent-publisher"
CHECK = "sandbox-tests"
PREFIX = f"https://api.github.com/repos/{OWNER}/{NAME}"

PAYLOADS = {
    f"{PREFIX}/pulls/7": {
        "number": 7, "state": "open", "merged": False, "draft": False,
        "head": {"sha": HEAD, "ref": "agent/issue-1", "repo": {"full_name": REPOSITORY}},
        "base": {"sha": BASE, "ref": "main"},
        "user": {"login": AUTHOR},
    },
    f"{PREFIX}/git/commits/{HEAD}": {"tree": {"sha": TREE}},
    f"{PREFIX}/commits/{HEAD}": {"commit": {"tree": {"sha": TREE}}},
    f"{PREFIX}/compare/{BASE}...{HEAD}": {"merge_base_commit": {"sha": BASE}, "status": "ahead"},
    f"{PREFIX}/commits/{HEAD}/check-runs?per_page=100": {
        "total_count": 1,
        "check_runs": [{
            "name": CHECK, "head_sha": HEAD, "status": "completed",
            "conclusion": "success", "completed_at": "2026-01-01T00:05:00Z",
            "app": {"slug": "external-ci"},
        }],
    },
    f"{PREFIX}/pulls/7/reviews?per_page=100&page=1": [{
        "id": 11, "user": {"login": REVIEWER}, "state": "APPROVED",
        "commit_id": HEAD, "submitted_at": "2026-01-01T00:06:00Z", "body": "Approved.",
    }],
    f"{PREFIX}/pulls/7/reviews?per_page=100": [{
        "id": 11, "user": {"login": REVIEWER}, "state": "APPROVED",
        "commit_id": HEAD, "submitted_at": "2026-01-01T00:06:00Z", "body": "Approved.",
    }],
    f"{PREFIX}/branches/main": {"commit": {"sha": BASE}},
    f"{PREFIX}/actions/runs?head_sha={HEAD}&event=pull_request&per_page=100": {
        "workflow_runs": [{"head_sha": HEAD, "pull_requests": [{"base": {"sha": BASE}}]}],
    },
    f"{PREFIX}/actions/runs/11": {
        "path": ".github/workflows/coordinator-cycle.yml", "head_sha": HEAD,
    },
    f"{PREFIX}/pulls/7/comments?per_page=100&page=1": [],
    f"{PREFIX}/pulls/7/files?per_page=100": [{
        "filename": "tests/test_agent_sandbox.py", "status": "modified",
        "additions": 1, "deletions": 0, "patch": "@@ -1 +1 @@",
    }],
}

GRAPHQL = {"data": {"repository": {"pullRequest": {"reviewThreads": {
    "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None},
}}}}}


class Response:
    def __init__(self, payload):
        self._payload = payload
        self.headers = {"X-RateLimit-Remaining": "4999"}

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fetch(url: str):
    if url == "https://api.github.com/graphql":
        return GRAPHQL
    if url in PAYLOADS:
        return PAYLOADS[url]
    raise AssertionError(f"unexpected GitHub URL requested: {url}")


class FakeLedgerStore:
    def __init__(self, *args, **kwargs):
        pass

    def load(self):
        checkpoint = ReviewCheckpoint(
            repository=REPOSITORY, pull_request=7,
            tested_base_sha=BASE, tested_tree_sha=TREE,
            required_checks=(CHECK,), auditor_logins=(REVIEWER,),
        )
        task = Task(
            task_id="issue-1-review", repository=REPOSITORY, title="Review",
            status=TaskStatus.AWAITING_REVIEW, priority=1,
            work_items=(), acceptance_criteria=(),
            checkpoint=encode_review_checkpoint(checkpoint),
        )
        return type("Version", (), {"snapshot": LedgerSnapshot((task,))})()


def completion_evidence(auditors=(REVIEWER,)):
    reader = GitHubCompletionEvidenceReader("read-token")
    with patch(
        "openfooty_agents.integrations.github_completion.urlopen",
        side_effect=lambda request, timeout=0: Response(fetch(request.full_url)),
    ):
        return reader.read(
            repository=REPOSITORY, pull_request=7,
            tested_base_sha=BASE, tested_tree_sha=TREE,
            required_checks=(CHECK,), auditor_logins=auditors,
        )


def merge_policy():
    return load_merge_policy(
        Path(__file__).resolve().parents[1] / "config" / "merge_policy.json", REPOSITORY,
    )


def merge_evidence():
    api = GitHubAPI("publisher-token", opener=lambda request, timeout=0: Response(fetch(request.full_url)))
    policy = merge_policy()
    with patch("openfooty_agents.coordinator.github_merge_runtime.GitHubContentsLedgerStore", FakeLedgerStore):
        return collect_evidence(api, REPOSITORY, 7, policy, ledger_token="ledger-token")


class EvidenceGateParityTests(unittest.TestCase):
    def test_both_gates_agree_on_the_head_and_published_tree(self):
        completion = completion_evidence()
        merge = merge_evidence()
        self.assertEqual(completion.pr_head_sha, merge.head_sha)
        self.assertEqual(completion.published_tree_sha, merge.published_tree_sha)
        # Completion proves descent through compare(); the merge gate proves it
        # through workflow-run provenance. Both must still name the same base.
        self.assertEqual(completion.tested_base_sha, merge.tested_base_sha)

    def test_both_gates_agree_on_lifecycle_state(self):
        completion = completion_evidence()
        merge = merge_evidence()
        self.assertEqual(completion.pr_state, merge.state)
        self.assertEqual(bool(completion.merged), bool(merge.merged))
        self.assertEqual(bool(completion.is_draft), bool(merge.is_draft))
        self.assertEqual(completion.author_id, merge.author_login)

    def test_both_gates_agree_on_the_required_check_outcome(self):
        completion = completion_evidence()
        merge = merge_evidence()
        completion_checks = {
            check.name: check.conclusion for check in completion.check_runs if check.name == CHECK
        }
        merge_checks = {check.name: check.conclusion for check in merge.checks if check.name == CHECK}
        self.assertEqual(completion_checks, merge_checks)
        self.assertEqual(completion_checks[CHECK], "success")

    def test_both_gates_use_the_latest_run_for_a_required_check(self):
        failed = {
            "name": CHECK, "head_sha": HEAD, "status": "completed",
            "conclusion": "failure", "completed_at": "2026-01-01T00:04:00Z",
            "app": {"slug": "external-ci"},
        }
        passed = {
            "name": CHECK, "head_sha": HEAD, "status": "completed",
            "conclusion": "success", "completed_at": "2026-01-01T00:05:00Z",
            "app": {"slug": "external-ci"},
        }
        with patch.dict(PAYLOADS, {
            f"{PREFIX}/commits/{HEAD}/check-runs?per_page=100": {
                "total_count": 2, "check_runs": [failed, passed],
            },
        }):
            completion = completion_evidence()
            merge = merge_evidence()
        self.assertEqual([check.conclusion for check in completion.check_runs], ["success"])
        self.assertEqual([check.conclusion for check in merge.checks], ["success"])

    def test_both_gates_agree_on_the_approving_reviewer_and_head(self):
        completion = completion_evidence()
        merge = merge_evidence()
        approvals = [
            review for review in merge.reviews
            if review.state == "APPROVED" and review.commit_sha == HEAD
        ]
        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0].login, completion.independent_review.reviewer_id)
        self.assertEqual(completion.review_decision, "approved")
        self.assertEqual(completion.review_reviewed_sha, HEAD)


    def test_both_gates_ignore_production_lane_checks(self):
        dispatch = {
            "name": "dispatch", "head_sha": HEAD, "status": "completed",
            "conclusion": "success", "completed_at": "2026-01-01T00:06:00Z",
            "details_url": f"https://github.com/{OWNER}/{NAME}/actions/runs/11/job/1",
        }
        with patch.dict(PAYLOADS, {
            f"{PREFIX}/commits/{HEAD}/check-runs?per_page=100": {
                "total_count": 2,
                "check_runs": [PAYLOADS[f"{PREFIX}/commits/{HEAD}/check-runs?per_page=100"]["check_runs"][0], dispatch],
            },
        }):
            completion = completion_evidence()
            merge = merge_evidence()
        self.assertEqual({check.name for check in completion.check_runs}, {CHECK})
        self.assertEqual({check.name for check in merge.checks}, {CHECK})

    def test_both_gates_block_an_untrusted_latest_change_request(self):
        reviews = [
            {
                "id": 11, "user": {"login": REVIEWER}, "state": "APPROVED",
                "commit_id": HEAD, "submitted_at": "2026-01-01T00:06:00Z",
                "body": "Approved.",
            },
            {
                "id": 12, "user": {"login": "outsider"}, "state": "CHANGES_REQUESTED",
                "commit_id": HEAD, "submitted_at": "2026-01-01T00:07:00Z",
                "body": "Please fix the failure path.",
            },
        ]
        with patch.dict(PAYLOADS, {
            f"{PREFIX}/pulls/7/reviews?per_page=100": reviews,
            f"{PREFIX}/pulls/7/reviews?per_page=100&page=1": reviews,
        }):
            completion = completion_evidence()
            merge = merge_evidence()
        self.assertEqual(completion.review_decision, "changes_requested")
        decision = evaluate_merge(merge, merge_policy())
        self.assertFalse(decision.should_merge)
        self.assertTrue(any(
            "latest reviewer decision still requests changes" in reason
            for reason in decision.reasons
        ))

    def test_both_gates_block_any_latest_change_request(self):
        reviews = [
            {
                "id": 11, "user": {"login": REVIEWER}, "state": "APPROVED",
                "commit_id": HEAD, "submitted_at": "2026-01-01T00:06:00Z",
                "body": "Approved.",
            },
            {
                "id": 12, "user": {"login": "second-auditor"}, "state": "CHANGES_REQUESTED",
                "commit_id": HEAD, "submitted_at": "2026-01-01T00:07:00Z",
                "body": "Please fix the failure path.",
            },
        ]
        with patch.dict(PAYLOADS, {
            f"{PREFIX}/pulls/7/reviews?per_page=100": reviews,
            f"{PREFIX}/pulls/7/reviews?per_page=100&page=1": reviews,
        }):
            completion = completion_evidence(auditors=(REVIEWER, "second-auditor"))
            merge = merge_evidence()
        self.assertEqual(completion.review_decision, "changes_requested")
        decision = evaluate_merge(merge, merge_policy())
        self.assertFalse(decision.should_merge)
        self.assertTrue(any(
            "latest reviewer decision still requests changes" in reason
            for reason in decision.reasons
        ))


class ParityTestCanFailTests(unittest.TestCase):
    """A parity assertion that cannot fail proves nothing."""

    def test_a_tree_disagreement_is_detected(self):
        divergent = dict(PAYLOADS)
        divergent[f"{PREFIX}/git/commits/{HEAD}"] = {"tree": {"sha": "9" * 40}}
        with patch.dict(PAYLOADS, divergent, clear=True):
            completion = completion_evidence()
            merge = merge_evidence()
        self.assertNotEqual(completion.published_tree_sha, merge.published_tree_sha)

    def test_a_head_disagreement_is_detected(self):
        divergent = dict(PAYLOADS)
        moved = "8" * 40
        divergent[f"{PREFIX}/pulls/7"] = dict(PAYLOADS[f"{PREFIX}/pulls/7"], head={
            "sha": moved, "ref": "agent/issue-1", "repo": {"full_name": REPOSITORY},
        })
        divergent[f"{PREFIX}/commits/{moved}"] = {"commit": {"tree": {"sha": TREE}}}
        divergent[f"{PREFIX}/commits/{moved}/check-runs?per_page=100"] = {
            "total_count": 1,
            "check_runs": [{
                "name": CHECK, "head_sha": moved, "status": "completed",
                "conclusion": "success", "completed_at": "2026-01-01T00:05:00Z",
                "app": {"slug": "external-ci"},
            }],
        }
        divergent[f"{PREFIX}/actions/runs?head_sha={moved}&event=pull_request&per_page=100"] = {
            "workflow_runs": [{"head_sha": moved, "pull_requests": [{"base": {"sha": BASE}}]}],
        }
        with patch.dict(PAYLOADS, divergent, clear=True):
            merge = merge_evidence()
        self.assertEqual(merge.head_sha, "8" * 40)
        self.assertNotEqual(merge.head_sha, HEAD)


if __name__ == "__main__":
    unittest.main()
