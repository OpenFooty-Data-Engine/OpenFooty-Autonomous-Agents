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

if __name__ == "__main__":
    unittest.main()
