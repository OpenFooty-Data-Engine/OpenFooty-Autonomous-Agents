from pathlib import Path
import unittest


class PublisherIdentityWorkflowTests(unittest.TestCase):
    def test_publisher_identity_is_pinned_to_the_configured_executor(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn("OPENFOOTY_EXPECTED_TASK_EXECUTOR_LOGIN: jacksonader003-ship-it", workflow)
        self.assertIn('if [[ "$login" != "$OPENFOOTY_EXPECTED_TASK_EXECUTOR_LOGIN" ]]', workflow)

    def test_authentication_failure_keeps_safe_github_diagnostics(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn("--write-out '%{http_code}'", workflow)
        self.assertIn("--dump-header", workflow)
        self.assertIn("x-github-request-id", workflow)
        self.assertIn("x-ratelimit-remaining", workflow)
        self.assertIn("retry_after=", workflow)
        self.assertIn("sso_header_present=", workflow)
        self.assertIn("response_file", workflow)

    def test_failed_authentication_still_stops_review_and_merge_stage(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn('if [[ "$status" != "200" ]]', workflow)
        self.assertIn("            exit 1", workflow)
        self.assertIn("Request independent reviews and merge eligible PRs", workflow)


if __name__ == "__main__":
    unittest.main()
