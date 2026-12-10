import unittest

from openfooty_agents.coordinator.central_pr_automation import (
    AutomationBlocked,
    audit_pr,
    merge_pr,
)


REPO = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
HEAD = "a" * 40
BASE = "b" * 40


class FakeAPI:
    def __init__(self, *, files=None, checks=None, reviews=None, unresolved=False, total_count=None):
        self.files = files if files is not None else [{
            "filename": "openfooty_agents/coordinator/example.py",
            "additions": 2, "deletions": 0, "patch": "+safe change",
        }]
        self.checks = checks if checks is not None else [
            {"name": "unit-tests", "head_sha": HEAD, "status": "completed", "conclusion": "success", "completed_at": "2026-12-09T12:00:00Z"},
            {"name": "offline-runtime-acceptance", "head_sha": HEAD, "status": "completed", "conclusion": "success", "completed_at": "2026-12-09T12:01:00Z"},
            {"name": "Optional proof", "head_sha": HEAD, "status": "completed", "conclusion": "skipped", "completed_at": "2026-12-09T12:02:00Z"},
        ]
        self.total_count = len(self.checks) if total_count is None else total_count
        self.reviews = reviews or []
        self.unresolved = unresolved
        self.calls = []

    def get(self, path):
        if path.startswith("/repos/") and path.count("/") == 3:
            return {"default_branch": "main"}
        if "/pulls/7" in path:
            return {
                "number": 7, "state": "open", "draft": False, "merged": False,
                "changed_files": len(self.files),
                "user": {"login": "publisher"},
                "head": {"sha": HEAD, "repo": {"full_name": REPO}},
                "base": {"ref": "main", "sha": BASE},
            }
        if "/check-runs?" in path:
            return {"total_count": self.total_count, "check_runs": self.checks}
        if "/git/ref/heads/main" in path:
            return {"object": {"sha": BASE}}
        raise AssertionError(path)

    def pages(self, path):
        if "/rulesets?" in path:
            return []
        if "/files?" in path:
            return self.files
        if "/reviews?" in path:
            return self.reviews
        raise AssertionError(path)

    def graphql(self, query, variables):
        return {"repository": {"pullRequest": {"reviewThreads": {
            "nodes": [{"isResolved": not self.unresolved}],
            "pageInfo": {"hasNextPage": False},
        }}}}

    def request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if method == "PUT":
            return {"merged": True, "sha": "c" * 40}
        return {"id": 1}


class CentralPRAutomationTests(unittest.TestCase):
    def test_required_checks_use_github_job_names_not_workflow_display_names(self):
        api = FakeAPI()
        result = audit_pr(api, REPO, 7, HEAD)
        self.assertEqual(result["status"], "approved")

    def test_auditor_approves_high_risk_exact_head_with_all_required_checks(self):
        api = FakeAPI()
        result = audit_pr(api, REPO, 7, HEAD)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(api.calls[0][0], "POST")
        self.assertEqual(api.calls[0][2]["event"], "APPROVE")
        self.assertIn(HEAD, api.calls[0][2]["body"])

    def test_auditor_does_not_duplicate_its_exact_head_approval(self):
        api = FakeAPI(reviews=[{
            "user": {"login": "github-actions[bot]"},
            "state": "APPROVED", "commit_id": HEAD,
        }])
        result = audit_pr(api, REPO, 7, HEAD)
        self.assertEqual(result["status"], "already_approved")
        self.assertEqual(api.calls, [])

    def test_auditor_fails_closed_on_incomplete_check_inventory(self):
        api = FakeAPI(total_count=4)
        with self.assertRaisesRegex(AutomationBlocked, "inventory"):
            audit_pr(api, REPO, 7, HEAD)

    def test_auditor_fails_closed_on_failed_optional_check(self):
        api = FakeAPI(checks=[
            {"name": "unit-tests", "head_sha": HEAD, "status": "completed", "conclusion": "success"},
            {"name": "offline-runtime-acceptance", "head_sha": HEAD, "status": "completed", "conclusion": "success"},
            {"name": "Security", "head_sha": HEAD, "status": "completed", "conclusion": "failure"},
        ])
        with self.assertRaisesRegex(AutomationBlocked, "unsuccessful"):
            audit_pr(api, REPO, 7, HEAD)

    def test_auditor_fails_closed_on_secret_like_diff(self):
        api = FakeAPI(files=[{
            "filename": "config/settings.py", "additions": 1, "deletions": 0,
            "patch": "+token = ghp_" + ("A" * 36),
        }])
        with self.assertRaisesRegex(AutomationBlocked, "credential"):
            audit_pr(api, REPO, 7, HEAD)

    def test_auditor_fails_closed_on_unresolved_threads(self):
        with self.assertRaisesRegex(AutomationBlocked, "Unresolved"):
            audit_pr(FakeAPI(unresolved=True), REPO, 7, HEAD)

    def test_auditor_fails_closed_when_event_head_is_stale(self):
        with self.assertRaisesRegex(AutomationBlocked, "changed"):
            audit_pr(FakeAPI(), REPO, 7, "f" * 40)

    def test_auto_merge_requires_trusted_exact_head_approval(self):
        api = FakeAPI(reviews=[{
            "user": {"login": "github-actions[bot]"},
            "state": "APPROVED", "commit_id": HEAD,
        }])
        result = merge_pr(api, REPO, 7, HEAD)
        self.assertEqual(result["status"], "merged")
        self.assertEqual(result["risk_tier"], "high")
        self.assertEqual(api.calls[0][0], "PUT")
        self.assertEqual(api.calls[0][2]["sha"], HEAD)

    def test_auto_merge_blocks_when_active_update_ruleset_has_no_bypass(self):
        class RulesetBlockedAPI(FakeAPI):
            def pages(self, path):
                if "/rulesets?" in path:
                    return [{"id": 12, "enforcement": "active"}]
                return super().pages(path)
            def get(self, path):
                if path.startswith("/repos/") and path.count("/") == 3:
                    return {"default_branch": "main"}
                if path.endswith("/rulesets/12"):
                    return {
                        "id": 12, "name": "Protect main", "enforcement": "active",
                        "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
                        "rules": [{"type": "update"}], "bypass_actors": [],
                    }
                return super().get(path)

        api = RulesetBlockedAPI(reviews=[{
            "user": {"login": "github-actions[bot]"},
            "state": "APPROVED", "commit_id": HEAD,
        }])
        with self.assertRaisesRegex(AutomationBlocked, "update restriction"):
            merge_pr(api, REPO, 7, HEAD)
        self.assertFalse(any(call[0] == "PUT" for call in api.calls))

    def test_auto_merge_rejects_stale_approval(self):
        api = FakeAPI(reviews=[{
            "user": {"login": "github-actions[bot]"},
            "state": "APPROVED", "commit_id": "f" * 40,
        }])
        with self.assertRaisesRegex(AutomationBlocked, "exact-head"):
            merge_pr(api, REPO, 7, HEAD)
        self.assertEqual(api.calls, [])

    def test_auto_merge_rejects_trusted_changes_requested_on_exact_head(self):
        api = FakeAPI(reviews=[
            {"user": {"login": "github-actions[bot]"}, "state": "APPROVED", "commit_id": HEAD},
            {"user": {"login": "CyGhJa002"}, "state": "CHANGES_REQUESTED", "commit_id": HEAD},
        ])
        with self.assertRaisesRegex(AutomationBlocked, "requested changes"):
            merge_pr(api, REPO, 7, HEAD)
        self.assertEqual(api.calls, [])


if __name__ == "__main__":
    unittest.main()
