import unittest
from unittest.mock import patch
from types import SimpleNamespace
import json

from openfooty_agents.coordinator.github_merge_runtime import (
    inspect_ruleset_merge_blockers, execute_gate,
)
from openfooty_agents.coordinator.merge_gate import MergePolicy

REPO = "owner/repo"

class RulesetPreflightTests(unittest.TestCase):
    def test_detects_active_update_rule_without_bypass_for_target_branch(self):
        class API:
            def pages(self, path):
                self.assert_path = path
                return [{"id": 12, "enforcement": "active"}]
            def get(self, path):
                if path == "/repos/owner/repo":
                    return {"default_branch": "main"}
                return {
                    "id": 12, "name": "Protect main", "enforcement": "active",
                    "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
                    "rules": [{"type": "update"}], "bypass_actors": [],
                }
        result = inspect_ruleset_merge_blockers(API(), REPO, "main")
        self.assertEqual(result["inspection"], "complete")
        self.assertEqual(result["blockers"][0]["reason"], "active_update_rule_has_no_bypass_actors")

    def test_ignores_ruleset_that_does_not_target_base_branch(self):
        class API:
            def pages(self, path):
                return [{"id": 12, "enforcement": "active"}]
            def get(self, path):
                if path == "/repos/owner/repo":
                    return {"default_branch": "main"}
                return {
                    "id": 12, "name": "Protect release", "enforcement": "active",
                    "conditions": {"ref_name": {"include": ["refs/heads/release"], "exclude": []}},
                    "rules": [{"type": "update"}], "bypass_actors": [],
                }
        result = inspect_ruleset_merge_blockers(API(), REPO, "main")
        self.assertEqual(result["blockers"], [])

    def test_ignores_update_rule_with_configured_bypass_actor(self):
        class API:
            def pages(self, path):
                return [{"id": 12, "enforcement": "active"}]
            def get(self, path):
                if path == "/repos/owner/repo":
                    return {"default_branch": "main"}
                return {
                    "id": 12, "name": "Protect main", "enforcement": "active",
                    "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
                    "rules": [{"type": "update"}], "bypass_actors": [{"actor_id": 123, "actor_type": "Integration", "bypass_mode": "always"}],
                }
        result = inspect_ruleset_merge_blockers(API(), REPO, "main")
        self.assertEqual(result["blockers"], [])
        self.assertEqual(result["active_update_rules"][0]["bypass_actor_count"], 1)

    def test_ruleset_read_permission_failure_is_reported_not_misclassified(self):
        class API:
            def pages(self, path):
                raise RuntimeError("github_api_http_403_forbidden")
        result = inspect_ruleset_merge_blockers(API(), REPO, "main")
        self.assertEqual(result["inspection"], "unavailable")
        self.assertEqual(result["reason"], "github_api_http_403_forbidden")

    def test_execute_gate_skips_merge_when_ruleset_update_has_no_bypass(self):
        class API:
            def __init__(self):
                self.calls = []
            def pages(self, path):
                return [{"id": 12, "enforcement": "active"}]
            def get(self, path):
                if path == "/repos/owner/repo":
                    return {"default_branch": "main"}
                return {
                    "id": 12, "name": "Protect main", "enforcement": "active",
                    "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
                    "rules": [{"type": "update"}], "bypass_actors": [],
                }
            def request(self, method, url, payload=None):
                self.calls.append((method, url, payload))
                return ({}, {})

        api = API()
        publisher_api = API()
        evidence = SimpleNamespace(base_branch="main", head_sha="d" * 40)
        policy = MergePolicy(
            version="test", enabled=True, dry_run=False,
            allowed_repositories=(REPO,), allowed_base_branches=("main",),
            required_checks=("unit-tests",), auditor_logins=("auditor",),
            owner_logins=(), merge_method="squash",
        )
        audit_json = json.dumps({"decision": {"audit_id": "audit-123"}})
        decision = SimpleNamespace(should_merge=True, audit_id="audit-123")
        with (
            patch("openfooty_agents.coordinator.github_merge_runtime.request_auditor_review"),
            patch("openfooty_agents.coordinator.github_merge_runtime.collect_evidence", return_value=evidence),
            patch("openfooty_agents.coordinator.github_merge_runtime.evaluate_merge", return_value=decision),
            patch("openfooty_agents.coordinator.github_merge_runtime.serialize_merge_audit", return_value=audit_json),
            patch("openfooty_agents.coordinator.github_merge_runtime.persist_audit"),
        ):
            result = execute_gate(
                api, REPO, 5, policy, True, ledger_token="ledger-token",
                evidence_api=publisher_api, review_api=publisher_api,
            )

        self.assertFalse(result["merged"])
        self.assertTrue(result["merge_blocked_by_ruleset"])
        self.assertFalse(any(call[0] == "PUT" for call in api.calls))
        self.assertTrue(any(call[0] == "POST" for call in publisher_api.calls))

if __name__ == "__main__":
    unittest.main()
