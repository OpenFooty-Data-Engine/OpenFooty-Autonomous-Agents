"""Regression tests for the OpenCode v2.5.1 mock acceptance activation path."""
from pathlib import Path
import unittest


class OpenCodeMockAcceptanceActivationTests(unittest.TestCase):
    def test_actual_inference_uses_standalone_session_activation(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "opencode_mock_acceptance.py"
        ).read_text(encoding="utf-8")

        self.assertIn('"run", "--standalone", "--model", "opencode/big-pickle"', source)
        self.assertIn(
            "completed = run(opencode_command, timeout=120, check=False)",
            source,
        )
        self.assertIn(
            'report["provider_registry_readiness_source"] = "standalone_session_activation"',
            source,
        )

    def test_early_provider_catalog_snapshot_is_not_a_hard_gate(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "opencode_mock_acceptance.py"
        ).read_text(encoding="utf-8")

        self.assertNotIn("registry_command =", source)
        self.assertNotIn("opencode_provider_model_not_registered", source)
        self.assertNotIn("completed = run(attached_opencode_command", source)


if __name__ == "__main__":
    unittest.main()
