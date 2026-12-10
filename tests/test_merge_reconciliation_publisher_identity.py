from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class MergeReconciliationPublisherIdentityTests(unittest.TestCase):
    def test_publisher_identity_is_pinned_to_owner_confirmed_account(self):
        workflow = (ROOT / ".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN: jacksonader003-ship-it", workflow)
        self.assertIn('if [[ "${login,,}" != "${OPENFOOTY_EXPECTED_PUBLISHER_LOGIN,,}" ]]', workflow)
        self.assertIn("Publisher token authenticated as", workflow)

    def test_failed_identity_check_reports_safe_github_diagnostics(self):
        workflow = (ROOT / ".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn("--write-out '%{http_code}'", workflow)
        self.assertIn("GitHub rejected publisher identity verification (HTTP", workflow)
        self.assertIn("X-GitHub-SSO", workflow)
        self.assertIn("retry-after:", workflow.lower())
        self.assertIn("x-ratelimit-remaining:", workflow.lower())
        self.assertNotIn("echo \"${TARGET_REPOSITORY_PUBLISHER_TOKEN}\"", workflow)

    def test_identity_failure_still_blocks_reconciliation(self):
        workflow = (ROOT / ".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn("exit 1", workflow)
        self.assertIn("Request independent reviews and merge eligible PRs", workflow)
        self.assertIn("run: python -m openfooty_agents.coordinator.production_cycle --reconcile-merges-only", workflow)


if __name__ == "__main__":
    unittest.main()
