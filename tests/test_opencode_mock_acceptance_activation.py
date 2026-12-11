"""Regression tests for the OpenCode v2.5.1 catalog-backed mock alias path."""
from pathlib import Path
import unittest


class OpenCodeMockAcceptanceActivationTests(unittest.TestCase):
    def test_actual_inference_uses_standalone_session_activation(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "opencode_mock_acceptance.py"
        ).read_text(encoding="utf-8")

        self.assertIn(
            '"run", "--standalone", "--model", "opencode/openfooty-mock"',
            source,
        )
        self.assertIn(
            "completed = run(opencode_command, timeout=120, check=False)",
            source,
        )
        self.assertIn(
            'report["provider_registry_readiness_source"] = "models_cli_after_plugin_activation"',
            source,
        )

    def test_live_model_registry_is_inspected_before_inference_without_becoming_a_gate(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "opencode_mock_acceptance.py"
        ).read_text(encoding="utf-8")

        registry_start = source.index("registry_command =")
        inference_start = source.index(
            "completed = run(opencode_command, timeout=120, check=False)"
        )
        self.assertLess(registry_start, inference_start)
        self.assertIn('"models", "--standalone"', source)
        self.assertIn(
            'report["registry_model_inventory_exit_code"] = registry.returncode',
            source,
        )
        self.assertIn(
            'report["registry_catalog_alias_model_ids"] = registry_models',
            source,
        )
        self.assertIn(
            'report["registry_selected_model_available"] = "opencode/openfooty-mock" in registry_models',
            source,
        )
        self.assertIn('value + ",readonly"', source)
        # Registry absence is diagnostic evidence, not a new pre-inference exit gate.
        self.assertNotIn("opencode_provider_model_not_registered", source)
        self.assertNotIn("completed = run(attached_opencode_command", source)


if __name__ == "__main__":
    unittest.main()
