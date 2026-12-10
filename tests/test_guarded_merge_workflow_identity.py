from pathlib import Path
import unittest


class GuardedMergeWorkflowIdentityTests(unittest.TestCase):
    def test_manual_gate_supplies_separate_role_credentials(self):
        workflow = Path(".github/workflows/guarded-merge-gate.yml").read_text()
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("contents: write", workflow)
        self.assertNotIn("pull-requests: write", workflow)
        self.assertNotIn("issues: write", workflow)
        self.assertNotIn("actions: read", workflow)
        self.assertIn("GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}", workflow)
        self.assertIn("OPENFOOTY_MERGE_TOKEN: ${{ secrets.OPENFOOTY_MERGE_TOKEN }}", workflow)
        self.assertIn("TARGET_REPOSITORY_PUBLISHER_TOKEN: ${{ secrets.TARGET_REPOSITORY_PUBLISHER_TOKEN }}", workflow)
        self.assertIn("CYBER_GHORST_PUBLISHER_TOKEN: ${{ secrets.CYBER_GHORST_PUBLISHER_TOKEN }}", workflow)
        self.assertIn("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN: jacksonader003-ship-it", workflow)
        self.assertIn("OPENFOOTY_EXPECTED_SECONDARY_PUBLISHER_LOGIN: Cyber-Ghorst", workflow)
        self.assertIn('if [ "$EXECUTE_MERGE" = "true" ]', workflow)
        self.assertIn("python -m openfooty_agents.coordinator.github_merge_runtime", workflow)


if __name__ == "__main__":
    unittest.main()
