import base64
import unittest

from openfooty_agents.coordinator.github_checks import (
    PRODUCTION_LANE_WORKFLOWS, check_is_evidence, latest_gating_checks,
)

HEAD = "a" * 40


def workflow_text(ref: str | None) -> str:
    checkout = "      - uses: actions/checkout@v7\n"
    if ref is not None:
        checkout += f"        with:\n          ref: {ref}\n"
    return f"on:\n  pull_request:\njobs:\n  build:\n    steps:\n{checkout}"


class FakeAPI:
    """Serves run metadata and workflow files the way GitHubAPI would."""

    def __init__(self, runs: dict[str, str], files: dict[str, str] | None = None):
        self.runs = runs
        self.files = files or {}
        self.contents_lookups = []

    def get(self, path: str):
        if "/contents/" in path:
            file_path, ref = path.split("/contents/", 1)[1].split("?ref=", 1)
            self.contents_lookups.append((file_path, ref))
            if file_path not in self.files:
                raise RuntimeError("github_api_not_found")
            return {
                "content": base64.b64encode(self.files[file_path].encode()).decode(),
                "encoding": "base64",
            }
        run_id = path.rsplit("/", 1)[-1]
        if run_id not in self.runs:
            raise RuntimeError("github_api_not_found")
        return {"path": self.runs[run_id], "head_sha": HEAD}


class CheckEvidenceTests(unittest.TestCase):
    PREFIX = "/repos/owner/repo"
    URL = "https://github.com/owner/repo/actions/runs/11/job/1"

    def check(self, name="unit-tests"):
        return {"name": name, "details_url": self.URL}

    def test_every_production_lane_workflow_is_excluded(self):
        for workflow in sorted(PRODUCTION_LANE_WORKFLOWS):
            api = FakeAPI({"11": workflow})
            self.assertFalse(
                check_is_evidence(api, self.PREFIX, self.check("dispatch")),
                f"{workflow} check must not gate a merge",
            )

    def test_unpinned_workflow_outside_the_allowlist_still_gates(self):
        api = FakeAPI({"11": ".github/workflows/tests.yml"},
                      {".github/workflows/tests.yml": workflow_text(None)})
        self.assertTrue(check_is_evidence(api, self.PREFIX, self.check()))

    def test_workflow_outside_the_allowlist_that_pins_main_is_excluded(self):
        # The gate must not depend on the repository's own tests to notice this:
        # a pull request can add the pin and weaken the test in the same change.
        api = FakeAPI({"11": ".github/workflows/tests.yml"},
                      {".github/workflows/tests.yml": workflow_text("main")})
        self.assertFalse(check_is_evidence(api, self.PREFIX, self.check()))
        self.assertEqual(api.contents_lookups, [(".github/workflows/tests.yml", HEAD)])

    def test_checkout_of_a_base_ref_expression_is_excluded(self):
        api = FakeAPI({"11": ".github/workflows/tests.yml"}, {
            ".github/workflows/tests.yml": workflow_text("${{ github.event.pull_request.base.sha }}"),
        })
        self.assertFalse(check_is_evidence(api, self.PREFIX, self.check()))

    def test_run_metadata_failure_is_treated_as_non_validating(self):
        api = FakeAPI({})
        self.assertFalse(check_is_evidence(api, self.PREFIX, self.check()))

    def test_unreadable_workflow_file_is_treated_as_non_validating(self):
        api = FakeAPI({"11": ".github/workflows/tests.yml"})
        self.assertFalse(check_is_evidence(api, self.PREFIX, self.check()))

    def test_programming_errors_are_not_swallowed(self):
        class API:
            def get(self, path):
                raise AttributeError("malformed client")

        with self.assertRaises(AttributeError):
            check_is_evidence(API(), self.PREFIX, self.check())

    def test_wrong_host_or_repository_never_reaches_the_api(self):
        class API:
            def get(self, path):
                raise AssertionError("untrusted URL must not cause an API lookup")

        api = API()
        for url in (
            "https://evil.example/owner/repo/actions/runs/11/job/1",
            "https://github.com/other/repo/actions/runs/11/job/1",
            "http://github.com/owner/repo/actions/runs/11/job/1",
        ):
            check = {"name": "unit-tests", "details_url": url}
            # Outside this repository's Actions runs, so outside this model:
            # an external app's check is left to the policy untouched.
            self.assertTrue(check_is_evidence(api, self.PREFIX, check))


class LatestGatingCheckTests(unittest.TestCase):
    PREFIX = "/repos/owner/repo"

    def test_production_lane_failure_is_dropped_and_a_real_failure_is_kept(self):
        api = FakeAPI(
            {"11": ".github/workflows/independent-review-dispatch.yml",
             "12": ".github/workflows/tests.yml"},
            {".github/workflows/tests.yml": workflow_text(None)},
        )
        raw = [
            {"name": "dispatch", "status": "completed", "conclusion": "failure",
             "completed_at": "2026-12-12T10:00:00Z",
             "details_url": "https://github.com/owner/repo/actions/runs/11/job/1"},
            {"name": "unit-tests", "status": "completed", "conclusion": "failure",
             "completed_at": "2026-12-12T10:00:00Z",
             "details_url": "https://github.com/owner/repo/actions/runs/12/job/1"},
        ]
        latest = latest_gating_checks(api, self.PREFIX, raw)
        self.assertNotIn("dispatch", latest)
        self.assertIn("unit-tests", latest)

    def test_required_check_that_pins_main_is_not_evidence(self):
        # Weakening tests.yml to run main would otherwise let an untested change
        # merge with a green unit-tests tick.
        api = FakeAPI({"12": ".github/workflows/tests.yml"},
                      {".github/workflows/tests.yml": workflow_text("main")})
        raw = [{"name": "unit-tests", "status": "completed", "conclusion": "success",
                "completed_at": "2026-12-12T10:00:00Z",
                "details_url": "https://github.com/owner/repo/actions/runs/12/job/1"}]
        self.assertEqual(latest_gating_checks(api, self.PREFIX, raw), {})

    def test_newest_check_per_name_wins(self):
        api = FakeAPI(
            {"1": ".github/workflows/tests.yml", "2": ".github/workflows/tests.yml"},
            {".github/workflows/tests.yml": workflow_text(None)},
        )
        raw = [
            {"name": "unit-tests", "conclusion": "failure", "completed_at": "2026-12-12T09:00:00Z",
             "details_url": "https://github.com/owner/repo/actions/runs/1/job/1"},
            {"name": "unit-tests", "conclusion": "success", "completed_at": "2026-12-12T11:00:00Z",
             "details_url": "https://github.com/owner/repo/actions/runs/2/job/1"},
        ]
        latest = latest_gating_checks(api, self.PREFIX, raw)
        self.assertEqual(latest["unit-tests"]["conclusion"], "success")

    def test_malformed_inventory_yields_nothing(self):
        self.assertEqual(latest_gating_checks(object(), self.PREFIX, None), {})


if __name__ == "__main__":
    unittest.main()
