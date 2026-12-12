"""The recorded activation decision and the live repository variables must agree."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from openfooty_agents.coordinator.activation import (
    activation_discrepancies, describe, load_activation,
)

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "activation.json"
WORKFLOW = ROOT / ".github" / "workflows" / "coordinator-cycle.yml"
DOCS = ROOT / "docs" / "OWNER_CONFIGURATION.md"


def state():
    return load_activation(CONFIG)


class ActivationRecordTests(unittest.TestCase):
    def test_recorded_switches_and_variables_are_consistent(self):
        record = state()
        self.assertTrue(record.switches)
        self.assertTrue(set(record.variables.values()) <= set(record.switches))

    def test_every_recorded_variable_is_actually_read_by_the_cycle(self):
        # A record that names a variable nobody reads proves nothing.
        workflow = WORKFLOW.read_text()
        for variable in state().variables:
            self.assertIn(
                f"vars.{variable}", workflow,
                f"{variable} is recorded but the coordinator cycle never reads it",
            )

    def test_cycle_runs_the_preflight_before_it_selects_work(self):
        workflow = WORKFLOW.read_text()
        preflight = workflow.find("--check-activation")
        queue = workflow.find("--check-queued")
        self.assertNotEqual(preflight, -1, "the cycle must run the activation preflight")
        self.assertLess(preflight, queue, "activation must be verified before work is selected")

    def test_docs_point_at_the_recorded_decision(self):
        docs = DOCS.read_text()
        self.assertIn("config/activation.json", docs)
        self.assertIn("--check-activation", docs)

    def test_record_holds_no_credentials(self):
        raw = json.loads(CONFIG.read_text())
        self.assertFalse(
            re.search(r"token|secret|key|password", json.dumps(raw), re.IGNORECASE),
            "the activation record must never hold credentials",
        )


class ActivationDiscrepancyTests(unittest.TestCase):
    def matching(self, **overrides):
        record = state()
        environ = {variable: "true" if record.switches[switch] else "false"
                   for variable, switch in record.variables.items()}
        environ.update(overrides)
        return environ

    def test_matching_variables_report_no_discrepancy(self):
        self.assertEqual(activation_discrepancies(state(), self.matching()), ())

    def test_disabled_switch_against_enabled_record_is_reported(self):
        variable = "OPENFOOTY_PRODUCTION_DISPATCH_ENABLED"
        found = activation_discrepancies(state(), self.matching(**{variable: "false"}))
        self.assertEqual(found, (f"{variable}=false_expected_true",))

    def test_unrecognised_value_is_reported_rather_than_treated_as_disabled(self):
        # The cycle gate treats anything but 'true' as off, so a typo would
        # silently disable a lane the record says is on.
        variable = "OPENFOOTY_PRODUCTION_DISPATCH_ENABLED"
        found = activation_discrepancies(state(), self.matching(**{variable: "ture"}))
        self.assertEqual(found, (f"{variable}=unrecognised_value",))

    def test_missing_variable_is_reported(self):
        variable = "OPENFOOTY_REVIEW_REPAIR_ENABLED"
        environ = self.matching()
        environ.pop(variable)
        self.assertIn(f"{variable}=false_expected_true",
                      activation_discrepancies(state(), environ))

    def test_summary_is_log_safe(self):
        summary = describe(state(), self.matching())
        self.assertEqual(summary["discrepancies"], [])
        self.assertTrue(all(isinstance(value, bool) for value in summary["variables"].values()))
        self.assertNotIn("rationale", summary)

    def test_malformed_records_are_rejected(self):
        for payload in (
            {"version": "activation-v0"},
            {"version": "activation-v1", "production_dispatch": "yes",
             "review_repair": True, "variables": {"A": "production_dispatch"}},
            {"version": "activation-v1", "production_dispatch": True,
             "review_repair": True, "variables": {"A": "unknown_switch"}},
            {"version": "activation-v1", "production_dispatch": True,
             "review_repair": True, "variables": {}},
        ):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "activation.json"
                path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_activation(path)


if __name__ == "__main__":
    unittest.main()
