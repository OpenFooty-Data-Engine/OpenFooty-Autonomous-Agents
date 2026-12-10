import unittest

from openfooty_agents.coordinator.github_checks import is_control_plane_reconciliation_check


class TrustedReconciliationCheckTests(unittest.TestCase):
    PREFIX = "/repos/owner/repo"

    def _check(self, url):
        return {"name": "reconcile", "details_url": url}

    def test_only_allowlisted_workflow_run_in_exact_repository_is_excluded(self):
        class API:
            def get(self, path):
                self.path = path
                return {"path": ".github/workflows/merge-reconciliation.yml"}

        api = API()
        check = self._check("https://github.com/owner/repo/actions/runs/123/job/1")
        self.assertTrue(is_control_plane_reconciliation_check(api, self.PREFIX, check))
        self.assertEqual(api.path, f"{self.PREFIX}/actions/runs/123")

    def test_unknown_reconcile_workflow_remains_a_blocking_check(self):
        class API:
            def get(self, path):
                return {"path": ".github/workflows/unknown.yml"}

        check = self._check("https://github.com/owner/repo/actions/runs/123/job/1")
        self.assertFalse(is_control_plane_reconciliation_check(API(), self.PREFIX, check))

    def test_unverifiable_provenance_fails_closed(self):
        class API:
            def get(self, path):
                raise RuntimeError("temporary API failure")

        check = self._check("https://github.com/owner/repo/actions/runs/123/job/1")
        self.assertFalse(is_control_plane_reconciliation_check(API(), self.PREFIX, check))

    def test_wrong_host_or_repository_is_never_excluded(self):
        class API:
            def get(self, path):
                raise AssertionError("untrusted URL must not cause an API lookup")

        api = API()
        self.assertFalse(is_control_plane_reconciliation_check(
            api, self.PREFIX,
            self._check("https://evil.example/owner/repo/actions/runs/123/job/1"),
        ))
        self.assertFalse(is_control_plane_reconciliation_check(
            api, self.PREFIX,
            self._check("https://github.com/other/repo/actions/runs/123/job/1"),
        ))


if __name__ == "__main__":
    unittest.main()
