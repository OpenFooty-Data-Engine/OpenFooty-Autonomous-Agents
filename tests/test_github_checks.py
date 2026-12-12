import unittest

from openfooty_agents.coordinator.github_checks import (
    PRODUCTION_LANE_WORKFLOWS, is_production_lane_check, latest_gating_checks,
)


class ProductionLaneCheckTests(unittest.TestCase):
    PREFIX = "/repos/owner/repo"

    def _check(self, name, url):
        return {"name": name, "details_url": url}

    def _api(self, path):
        class API:
            def __init__(self, workflow_path):
                self.workflow_path = workflow_path
                self.path = ""
            def get(self, requested):
                self.path = requested
                return {"path": self.workflow_path}
        return API(path)

    def test_every_production_lane_status_is_excluded(self):
        # `dispatch` and `reconcile` check out main, so their result says nothing
        # about the PR head even though GitHub attaches it there.
        for workflow in sorted(PRODUCTION_LANE_WORKFLOWS):
            for name in ("dispatch", "reconcile", "repair-only", "unit-tests"):
                check = self._check(name, "https://github.com/owner/repo/actions/runs/123/job/1")
                self.assertTrue(
                    is_production_lane_check(self._api(workflow), self.PREFIX, check),
                    f"{workflow} check {name} must not gate a merge",
                )

    def test_head_validation_check_from_another_workflow_still_gates(self):
        check = self._check("unit-tests", "https://github.com/owner/repo/actions/runs/123/job/1")
        self.assertFalse(is_production_lane_check(
            self._api(".github/workflows/tests.yml"), self.PREFIX, check))

    def test_unknown_workflow_remains_a_blocking_check(self):
        check = self._check("dispatch", "https://github.com/owner/repo/actions/runs/123/job/1")
        self.assertFalse(is_production_lane_check(
            self._api(".github/workflows/unknown.yml"), self.PREFIX, check))

    def test_transport_failure_keeps_the_check_blocking(self):
        class API:
            def get(self, path):
                raise RuntimeError("github_api_transport_error")

        check = self._check("dispatch", "https://github.com/owner/repo/actions/runs/123/job/1")
        self.assertFalse(is_production_lane_check(API(), self.PREFIX, check))

    def test_programming_errors_are_not_swallowed(self):
        # Only the API client's RuntimeError is a transport condition. A bug in
        # provenance handling must surface instead of silently blocking a merge.
        class API:
            def get(self, path):
                raise AttributeError("malformed client")

        check = self._check("dispatch", "https://github.com/owner/repo/actions/runs/123/job/1")
        with self.assertRaises(AttributeError):
            is_production_lane_check(API(), self.PREFIX, check)

    def test_wrong_host_or_repository_is_never_excluded(self):
        class API:
            def get(self, path):
                raise AssertionError("untrusted URL must not cause an API lookup")

        api = API()
        for url in (
            "https://evil.example/owner/repo/actions/runs/123/job/1",
            "https://github.com/other/repo/actions/runs/123/job/1",
        ):
            self.assertFalse(is_production_lane_check(api, self.PREFIX, self._check("dispatch", url)))


class LatestGatingCheckTests(unittest.TestCase):
    PREFIX = "/repos/owner/repo"

    def test_failed_production_lane_check_is_dropped_and_a_real_failure_is_kept(self):
        class API:
            def get(self, path):
                run_id = path.rsplit("/", 1)[-1]
                return {"path": ".github/workflows/independent-review-dispatch.yml"
                        if run_id == "11" else ".github/workflows/tests.yml"}

        raw = [
            {"name": "dispatch", "status": "completed", "conclusion": "failure",
             "completed_at": "2026-12-12T10:00:00Z",
             "details_url": "https://github.com/owner/repo/actions/runs/11/job/1"},
            {"name": "unit-tests", "status": "completed", "conclusion": "failure",
             "completed_at": "2026-12-12T10:00:00Z",
             "details_url": "https://github.com/owner/repo/actions/runs/12/job/1"},
        ]
        latest = latest_gating_checks(API(), self.PREFIX, raw)
        self.assertNotIn("dispatch", latest)
        self.assertIn("unit-tests", latest)

    def test_newest_check_per_name_wins(self):
        class API:
            def get(self, path):
                return {"path": ".github/workflows/tests.yml"}

        raw = [
            {"name": "unit-tests", "conclusion": "failure", "completed_at": "2026-12-12T09:00:00Z",
             "details_url": "https://github.com/owner/repo/actions/runs/1/job/1"},
            {"name": "unit-tests", "conclusion": "success", "completed_at": "2026-12-12T11:00:00Z",
             "details_url": "https://github.com/owner/repo/actions/runs/2/job/1"},
        ]
        latest = latest_gating_checks(API(), self.PREFIX, raw)
        self.assertEqual(latest["unit-tests"]["conclusion"], "success")

    def test_malformed_inventory_yields_nothing(self):
        self.assertEqual(latest_gating_checks(object(), self.PREFIX, None), {})


if __name__ == "__main__":
    unittest.main()
