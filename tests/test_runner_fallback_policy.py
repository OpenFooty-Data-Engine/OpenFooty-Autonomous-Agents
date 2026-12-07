from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
EXPECTED_RUNNER = "runs-on: ${{ vars.OPENFOOTY_CI_RUNNER || 'blacksmith-2vcpu-ubuntu-2604' }}"


class RunnerFallbackPolicyTests(unittest.TestCase):
    def test_every_private_workflow_job_uses_the_shared_runner_selector(self):
        workflow_files = sorted(WORKFLOWS.glob("*.yml"))
        self.assertTrue(workflow_files, "workflow files must be present")
        jobs = 0
        for path in workflow_files:
            lines = path.read_text(encoding="utf-8").splitlines()
            runner_lines = [line.strip() for line in lines if "runs-on:" in line]
            for line in runner_lines:
                jobs += 1
                self.assertEqual(line, EXPECTED_RUNNER, f"runner policy drift in {path.name}")
        self.assertGreater(jobs, 0)

    def test_fallback_documentation_names_both_supported_runners(self):
        doc = (ROOT / "docs" / "RUNNER_FALLBACK.md").read_text(encoding="utf-8")
        self.assertIn("blacksmith-2vcpu-ubuntu-2604", doc)
        self.assertIn("ubuntu-latest", doc)
        self.assertIn("OPENFOOTY_CI_RUNNER", doc)
        self.assertIn("Do not enable paid overages", doc)


if __name__ == "__main__":
    unittest.main()
