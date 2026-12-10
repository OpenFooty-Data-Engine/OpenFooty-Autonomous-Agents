from __future__ import annotations

from pathlib import Path
import re
import unittest


class ControlledSandboxWorkflowTriggerTests(unittest.TestCase):
    def test_sandbox_cycle_is_manual_only_and_requires_both_confirmations(self):
        workflow = (
            Path(__file__).resolve().parents[1]
            / ".github"
            / "workflows"
            / "controlled-sandbox-only-cycle.yml"
        ).read_text(encoding="utf-8")

        trigger_section = workflow.split("\npermissions:", 1)[0]
        self.assertIn("\n  workflow_dispatch:", trigger_section)
        self.assertNotRegex(workflow, re.compile(r"(?m)^\s+schedule:"))
        self.assertNotIn("github.event_name == 'schedule'", workflow)
        self.assertRegex(
            workflow,
            re.compile(
                r"(?m)^\s+if:\s*\$\{\{\s*github\.event_name\s*==\s*"
                r"'workflow_dispatch'.*inputs\.confirm_sandbox_only\s*==\s*true"
                r".*inputs\.confirm_zero_cost_provider\s*==\s*true"
            ),
        )


if __name__ == "__main__":
    unittest.main()
