from pathlib import Path
import unittest


class ReconciliationTriggerPolicyTests(unittest.TestCase):
    def test_review_dispatch_uses_full_scheduled_inventory_not_startup_failing_pr_hooks(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertNotIn("pull_request:", workflow)
        self.assertIn("pull_request_review:", workflow)
        self.assertIn("types: [submitted]", workflow)
        self.assertIn("scheduled full inventory is", workflow)
        self.assertIn('      - "Network-Restricted Offline Runtime Acceptance"', workflow)
        # Approval to merge must not wait for a throttled cron slot.
        self.assertIn('      - "Independent PR review dispatch"', workflow)
        self.assertIn("github.event.workflow_run.name == 'Independent PR review dispatch'", workflow)
        self.assertIn("ref: main", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertIn("github.event.workflow_run.conclusion == 'success'", workflow)
        self.assertIn("github.event.workflow_run.event == 'pull_request'", workflow)
        self.assertIn("github.event.workflow_run.head_branch == 'main'", workflow)
        self.assertIn("Verify independent auditor credential identity", workflow)
        self.assertIn("expected CyGhJa002", workflow)
        self.assertIn("--reconcile-merges-only", workflow)
        self.assertNotIn("--review-open-prs-only", workflow)

    def test_the_gate_wakes_when_the_external_check_app_finishes(self):
        # A high-risk pull request waits for an external review app's check,
        # which is not a workflow run, so workflow_run cannot wake the gate.
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn("check_suite:", workflow)
        self.assertIn("github.event.check_suite.app.slug == 'kilo-code-bot'", workflow)
        self.assertIn("github.event.check_suite.conclusion == 'success'", workflow)

    def test_review_dispatch_and_merge_gate_do_not_share_a_concurrency_group(self):
        # GitHub keeps one pending run per concurrency group, so two workflows
        # in one group evict each other's queued runs: a review dispatch is
        # cancelled and a dispatched merge never starts.
        import re

        groups = {}
        for name in ("independent-review-dispatch.yml", "merge-reconciliation.yml"):
            workflow = Path(".github/workflows", name).read_text()
            match = re.search(r"^concurrency:\n(?:.*\n)*?\s+group: (\S+)", workflow, re.MULTILINE)
            self.assertIsNotNone(match, name)
            self.assertIn("cancel-in-progress: false", workflow)
            groups[name] = match.group(1)
        self.assertNotEqual(groups["independent-review-dispatch.yml"], groups["merge-reconciliation.yml"])

    def test_scheduled_recovery_and_manual_operator_trigger_remain(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn('cron: "7,22,37,52 * * * *"', workflow)
        self.assertIn("cancel-in-progress: false", workflow)

    def test_the_gate_wakes_the_review_dispatch_for_a_new_registration(self):
        # Registering a pull request for review is useless when nothing reviews
        # it, and the schedule is throttled, so the gate dispatches the review.
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn("actions: write", workflow)
        self.assertIn(
            "gh workflow run independent-review-dispatch.yml --repo \"$GITHUB_REPOSITORY\"",
            workflow,
        )
        self.assertIn("registered_for_independent_review", workflow)
        # A pipeline reports the exit status of its last command, so a failing
        # gate would pass the step when its JSON is piped into tee.
        self.assertIn("set -o pipefail", workflow)

    def test_reconciliation_keeps_identity_and_review_gate_steps(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertNotIn("Verify primary publisher or rate-limit-only secondary failover", workflow)
        self.assertIn("Reconcile independent reviews and execute eligible guarded merges", workflow)
        self.assertIn("--reconcile-merges-only", workflow)
        self.assertIn("The merge engine remains fail-closed", workflow)
        self.assertIn("TARGET_REPOSITORY_PUBLISHER_TOKEN: ${{ secrets.TARGET_REPOSITORY_PUBLISHER_TOKEN }}", workflow)
        self.assertIn("CYBER_GHORST_PUBLISHER_TOKEN: ${{ secrets.CYBER_GHORST_PUBLISHER_TOKEN }}", workflow)
        self.assertIn("OPENFOOTY_AUDITOR_TOKEN: ${{ secrets.OPENFOOTY_AUDITOR_TOKEN }}", workflow)


if __name__ == "__main__":
    unittest.main()
