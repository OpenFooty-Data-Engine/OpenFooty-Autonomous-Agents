import json
import unittest
from email.message import Message

from openfooty_agents.coordinator.github_merge_runtime import GitHubAPI
from openfooty_agents.coordinator.github_request_governor import GitHubRequestGovernor


class _Response:
    def __init__(self, payload, headers=None):
        self.payload = payload
        self.headers = headers or Message()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class GitHubAPIRequestGovernorIntegrationTests(unittest.TestCase):
    def test_get_cache_is_cycle_local_and_fresh_read_bypasses_it(self):
        calls = []

        def opener(request, timeout=30):
            calls.append((request.get_method(), request.full_url))
            return _Response({"state": "open"})

        governor = GitHubRequestGovernor()
        api = GitHubAPI("publisher-token", opener=opener, governor=governor, identity_label="publisher")
        self.assertEqual(api.get("/repos/owner/repo/pulls/1"), {"state": "open"})
        self.assertEqual(api.get("/repos/owner/repo/pulls/1"), {"state": "open"})
        self.assertEqual(len(calls), 1)
        api.get("/repos/owner/repo/pulls/1", fresh=True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(governor.snapshot()["cached_reads"], 1)

    def test_mutation_invalidates_shared_cache_for_other_clients(self):
        calls = []

        def opener(request, timeout=30):
            calls.append(request.get_method())
            return _Response({"ok": True})

        governor = GitHubRequestGovernor()
        reader = GitHubAPI("publisher-token", opener=opener, governor=governor, identity_label="publisher")
        writer = GitHubAPI("publisher-token", opener=opener, governor=governor, identity_label="publisher")
        reader.get("/repos/owner/repo/pulls/1")
        reader.get("/repos/owner/repo/pulls/1")
        writer.request("POST", "https://api.github.com/repos/owner/repo/issues/1/comments", {"body": "audit"})
        reader.get("/repos/owner/repo/pulls/1")
        self.assertEqual(calls, ["GET", "POST", "GET"])
        self.assertEqual(governor.snapshot()["cache_invalidations"], 1)

    def test_request_budget_is_shared_across_distinct_api_clients(self):
        governor = GitHubRequestGovernor(max_requests=1)
        api_a = GitHubAPI("publisher-token", opener=lambda *a, **k: _Response({}), governor=governor, identity_label="publisher")
        api_b = GitHubAPI("merge-token", opener=lambda *a, **k: _Response({}), governor=governor, identity_label="merge")
        api_a.get("/repos/owner/repo")
        with self.assertRaisesRegex(RuntimeError, "request_budget_exhausted"):
            api_b.get("/repos/owner/repo")
        self.assertEqual(governor.snapshot()["requests"], 1)


if __name__ == "__main__":
    unittest.main()
