from pathlib import Path
import unittest


class ReconciliationTriggerPolicyTests(unittest.TestCase):
    def test_only_final_offline_acceptance_wakes_pr_reconciliation(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn('workflows: ["Network-Restricted Offline Runtime Acceptance"]', workflow)
        self.assertNotIn('"Agent Runtime Tests", "Network-Restricted Offline Runtime Acceptance"', workflow)
        self.assertNotIn("pull_request_target:", workflow)
        self.assertIn("github.event.workflow_run.conclusion == 'success'", workflow)
        self.assertIn("github.event.workflow_run.event == 'pull_request'", workflow)

    def test_scheduled_recovery_and_manual_operator_trigger_remain(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn('cron: "7,22,37,52 * * * *"', workflow)
        self.assertIn("cancel-in-progress: false", workflow)

    def test_reconciliation_keeps_identity_and_review_gate_steps(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertNotIn("Verify primary publisher or rate-limit-only secondary failover", workflow)
        self.assertIn("Request independent reviews and merge eligible PRs", workflow)
        self.assertIn("TARGET_REPOSITORY_PUBLISHER_TOKEN: ${{ secrets.TARGET_REPOSITORY_PUBLISHER_TOKEN }}", workflow)
        self.assertIn("CYBER_GHORST_PUBLISHER_TOKEN: ${{ secrets.CYBER_GHORST_PUBLISHER_TOKEN }}", workflow)
        self.assertIn("OPENFOOTY_AUDITOR_TOKEN: ${{ secrets.OPENFOOTY_AUDITOR_TOKEN }}", workflow)


if __name__ == "__main__":
    unittest.main()
