from pathlib import Path
import unittest


class PublisherIdentityDiagnosticsWorkflowTests(unittest.TestCase):
    def test_manual_diagnostics_are_explicitly_confirmed_and_read_only(self):
        workflow = Path(".github/workflows/publisher-identity-diagnostics.yml").read_text()
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("confirm_identity_only:", workflow)
        self.assertIn("confirm_no_write:", workflow)
        self.assertIn("default: false", workflow)
        self.assertIn("contents: read", workflow)
        self.assertIn("https://api.github.com/user", workflow)
        self.assertIn("TARGET_REPOSITORY_PUBLISHER_TOKEN", workflow)
        self.assertIn("CYBER_GHORST_PUBLISHER_TOKEN", workflow)
        self.assertNotIn("contents: write", workflow)

    def test_diagnostics_never_call_write_endpoints_or_retry(self):
        workflow = Path(".github/workflows/publisher-identity-diagnostics.yml").read_text()
        self.assertNotIn("-X POST", workflow)
        self.assertNotIn("-X PUT", workflow)
        self.assertNotIn("-X PATCH", workflow)
        self.assertNotIn("-X DELETE", workflow)
        self.assertNotIn("--retry", workflow)
        self.assertIn("--max-time 20", workflow)


if __name__ == "__main__":
    unittest.main()
