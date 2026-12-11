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
            '"run", "--standalone", "--model", "openfooty-mock/openfooty-mock"',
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


    def test_live_http_registry_is_probed_for_provider_model_and_plugin_activation(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "opencode_mock_acceptance.py"
        ).read_text(encoding="utf-8")

        self.assertIn('"serve", "--hostname", "127.0.0.1", "--port", "4096"', source)
        self.assertIn('("/api/provider", "/api/model", "/api/plugin")', source)
        self.assertIn('password = secrets.token_urlsafe(32)', source)
        self.assertIn('"OPENCODE_PASSWORD": password', source)
        self.assertIn('("opencode:" + password).encode("utf-8")', source)
        self.assertIn('headers={"Authorization": auth}', source)
        self.assertIn('with open_api(path, timeout=5) as response:', source)
        # The password is ephemeral, local to the probe process, and never emitted.
        self.assertNotIn('OPENCODE_PASSWORD=', source)

        self.assertIn('report["runtime_api_provider_ids"]', source)
        self.assertIn('report["runtime_api_model_ids"]', source)
        self.assertIn('report["runtime_api_plugin_ids"]', source)
        self.assertIn('runtime_probe_prefix[index] = value + ",readonly"', source)
        # API diagnostics are evidence only; no registration check bypasses inference.
        self.assertNotIn('raise RuntimeError("runtime_api_', source)

    def test_provider_registry_probe_captures_bounded_server_startup_diagnostics(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "opencode_mock_acceptance.py"
        ).read_text(encoding="utf-8")

        self.assertIn('"trusted_config_file"]', source)
        self.assertIn('"expected_global_config_path": "/tmp/opencode/opencode.json"', source)
        self.assertIn('server_stderr = p.communicate(timeout=2)', source)
        self.assertIn('"server_stderr_diagnostics"] = relevant[-30:]', source)
        self.assertIn('("error", "warn", "provider", "config", "plugin", "package", "import", "failed")', source)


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
            'report["registry_selected_model_available"] = "openfooty-mock/openfooty-mock" in registry_models',
            source,
        )
        self.assertIn('value + ",readonly"', source)
        # Registry absence is diagnostic evidence, not a new pre-inference exit gate.
        self.assertNotIn("opencode_provider_model_not_registered", source)
        self.assertNotIn("completed = run(attached_opencode_command", source)


if __name__ == "__main__":
    unittest.main()
