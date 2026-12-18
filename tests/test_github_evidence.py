import unittest

from openfooty_agents.coordinator.github_evidence import (
    latest_check_runs, latest_review_by_login,
)


class LatestCheckRunTests(unittest.TestCase):
    def test_mixed_utc_offsets_are_compared_as_instants(self):
        earlier = {
            "name": "unit-tests", "conclusion": "failure",
            "completed_at": "2026-01-01T10:00:00+02:00",
        }
        later = {
            "name": "unit-tests", "conclusion": "success",
            "completed_at": "2026-01-01T09:00:00Z",
        }
        latest = latest_check_runs([earlier, later])
        self.assertEqual(latest["unit-tests"]["conclusion"], "success")

    def test_newest_run_wins_per_name(self):
        runs = [
            {"name": "a", "conclusion": "failure", "completed_at": "2026-01-01T09:00:00Z"},
            {"name": "a", "conclusion": "success", "completed_at": "2026-01-01T10:00:00Z"},
            {"name": "b", "conclusion": "success", "completed_at": "2026-01-01T09:30:00Z"},
        ]
        latest = latest_check_runs(runs)
        self.assertEqual(latest["a"]["conclusion"], "success")
        self.assertEqual(latest["b"]["conclusion"], "success")


class LatestReviewTests(unittest.TestCase):
    def test_mixed_utc_offsets_are_compared_as_instants(self):
        reviews = [
            {"user": {"login": "auditor"}, "state": "APPROVED",
             "submitted_at": "2026-01-01T10:00:00+02:00"},
            {"user": {"login": "auditor"}, "state": "CHANGES_REQUESTED",
             "submitted_at": "2026-01-01T09:00:00Z"},
        ]
        latest = latest_review_by_login(reviews)
        self.assertEqual(latest["auditor"]["state"], "CHANGES_REQUESTED")

    def test_change_request_wins_an_equal_timestamp_tie(self):
        for order in (("APPROVED", "CHANGES_REQUESTED"), ("CHANGES_REQUESTED", "APPROVED")):
            reviews = [
                {"user": {"login": "auditor"}, "state": state,
                 "submitted_at": "2026-01-01T09:00:00Z"}
                for state in order
            ]
            with self.subTest(order=order):
                latest = latest_review_by_login(reviews)
                self.assertEqual(latest["auditor"]["state"], "CHANGES_REQUESTED")

    def test_pending_review_is_not_a_decision(self):
        reviews = [
            {"user": {"login": "auditor"}, "state": "APPROVED",
             "submitted_at": "2026-01-01T09:00:00Z"},
            {"user": {"login": "auditor"}, "state": "PENDING", "submitted_at": None},
        ]
        latest = latest_review_by_login(reviews)
        self.assertEqual(latest["auditor"]["state"], "APPROVED")

    def test_malformed_submitted_review_is_marked_and_excluded(self):
        for review in (
            {"state": "APPROVED", "submitted_at": "2026-01-01T09:00:00Z"},
            {"user": {"login": "auditor"}, "state": "APPROVED", "submitted_at": None},
        ):
            with self.subTest(review=review):
                selection = latest_review_by_login([review])
                self.assertTrue(selection.malformed)
                self.assertEqual(dict(selection), {})


if __name__ == "__main__":
    unittest.main()
