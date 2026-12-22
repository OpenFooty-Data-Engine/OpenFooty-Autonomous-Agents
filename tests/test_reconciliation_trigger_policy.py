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

    def test_the_gate_waits_for_the_external_check_inside_its_own_run(self):
        # A high-risk pull request waits for an external review app's check,
        # which is not a workflow run: workflow_run cannot see it finish and a
        # check_suite trigger startup-fails on this workflow, so the gate waits
        # for the inventory itself rather than leaving the merge to a wake-up
        # that does not exist.
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertNotIn("check_suite:", workflow)
        self.assertIn("High-risk check is not complete on exact head", workflow)
        self.assertIn('for attempt in $(seq 1 "$polls"); do', workflow)
        self.assertIn("sleep 30", workflow)
        self.assertIn("set -o pipefail", workflow)

    def test_the_in_run_wait_spans_the_queued_check_tolerance(self):
        # A queued check that never starts stops blocking only once the policy
        # tolerance passes. A fixed short poll window ends before that, so the
        # tolerance is unreachable and the merge waits for an unrelated event.
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        self.assertIn("max_queued_check_wait_minutes", workflow)
        self.assertIn('polls=$(( tolerance_minutes * 2 + 10 ))', workflow)
        self.assertIn("timeout-minutes: 60", workflow)
        self.assertIn('if [ "$polls" -lt 20 ]; then polls=20; fi', workflow)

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
