import json
import tempfile
import unittest
from pathlib import Path

from openfooty_agents.providers.cooldowns import CooldownLedger, FileCooldownStore
from openfooty_agents.providers.cost_report import build_cost_report, write_cost_report


class CostReportTests(unittest.TestCase):
    def test_report_is_zero_cost_and_never_prints_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = CooldownLedger(
                FileCooldownStore(Path(directory) / "cooldowns.json"),
            )
            report = build_cost_report(
                {
                    "GEMINI_API_KEY": "secret-value",
                    "GEMINI_FREE_MODELS": "gemini-3.8-flash",
                    "GEMINI_ZERO_COST_CONFIRMED": "true",
                },
                run_summary={"cycles_run": 2},
                ledger=ledger,
            )
        self.assertEqual(report["paid_spend_usd"], 0)
        self.assertTrue(report["zero_cost_policy"])
        self.assertFalse(report["network_requests_made"])
        self.assertFalse(report["credentials_printed"])
        self.assertEqual(report["run"], {"cycles_run": 2})
        self.assertIn("gemini", report["ready_providers"])
        self.assertNotIn("secret-value", json.dumps(report))

    def test_write_cost_report_includes_the_run_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            write_cost_report(
                path, environ={}, run_summary={"cycles_run": 3, "task_outcome": "completed"},
            )
            report = json.loads(path.read_text())
        self.assertEqual(report["run"]["cycles_run"], 3)
        self.assertEqual(report["run"]["task_outcome"], "completed")

    def test_write_cost_report_creates_parent_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "report.json"
            written = write_cost_report(path, environ={}, run_summary={})
            self.assertEqual(written, path)
            self.assertEqual(json.loads(path.read_text())["paid_spend_usd"], 0)


if __name__ == "__main__":
    unittest.main()
