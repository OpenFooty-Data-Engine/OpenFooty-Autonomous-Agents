from pathlib import Path
import unittest


class PublisherIdentityWorkflowTests(unittest.TestCase):
    def test_both_publisher_accounts_are_identity_pinned_in_reconciliation(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn("OPENFOOTY_EXPECTED_TASK_EXECUTOR_LOGIN: jacksonader003-ship-it", workflow)
        self.assertIn("OPENFOOTY_EXPECTED_SECONDARY_PUBLISHER_LOGIN: Cyber-Ghorst", workflow)
        self.assertIn("CYBER_GHORST_PUBLISHER_TOKEN: ${{ secrets.CYBER_GHORST_PUBLISHER_TOKEN }}", workflow)
        self.assertIn("rate limit", workflow)
        self.assertIn("Secondary publisher is unavailable or failed identity verification", workflow)

    def test_permission_restrictions_are_checked_before_rate_limit_fallback(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        permission_check = workflow.index('if [[ "$message" == *"resource not accessible"*')
        rate_limit_check = workflow.index('if [[ "$status" == "429"')
        self.assertLess(permission_check, rate_limit_check)
        self.assertIn("failover is not allowed", workflow)
    def test_authentication_failure_keeps_safe_github_diagnostics(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn("--write-out '%{http_code}'", workflow)
        self.assertIn("--dump-header", workflow)
        self.assertIn("x-github-request-id", workflow)
        self.assertIn("x-ratelimit-remaining", workflow)
        self.assertIn("retry_after=", workflow)
        self.assertIn("sso_header_present=", workflow)
        self.assertIn("response_file", workflow)

    def test_only_rate_limit_failure_can_activate_secondary_and_other_failures_stop(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn('if [[ "$status" == "429" || "$remaining" == "0" || "$message" == *"rate limit"* ]]', workflow)
        self.assertIn("Primary publisher failure is not eligible for credential failover", workflow)
        self.assertIn("Request independent reviews and merge eligible PRs", workflow)
        self.assertIn("exit 1", workflow)


if __name__ == "__main__":
    unittest.main()
