import json
import pathlib
import tempfile
import unittest

from scripts.opencode_mock_server import CANARY, MODEL_ID, State


class OpenCodeMockAcceptanceTests(unittest.TestCase):
    def payload(self, tool_count=0):
        messages = [{"role": "user", "content": "Change VALUE from 1 to 2"}]
        for index in range(tool_count):
            messages.append({"role": "tool", "tool_call_id": f"call-{index}", "content": "ok"})
        return {
            "model": MODEL_ID,
            "messages": messages,
            "tools": [
                {"type": "function", "function": {"name": "read", "parameters": {}}},
                {"type": "function", "function": {"name": "edit", "parameters": {}}},
            ],
        }

    def headers(self, **values):
        class Headers(dict):
            def get(self, key, default=None):
                return super().get(key, default)
        return Headers(values)

    def test_mock_sequence_is_read_edit_final(self):
        state = State()
        phases = []
        for count in range(3):
            status, result = state.handle(self.payload(count), self.headers())
            self.assertEqual(status, 200)
            phases.append(state.phases[-1])
            if count == 0:
                self.assertEqual(result["tool_calls"][0]["function"]["name"], "read")
            elif count == 1:
                self.assertEqual(result["tool_calls"][0]["function"]["name"], "edit")
            else:
                self.assertIn("VALUE from 1 to 2", result["content"])
        self.assertEqual(phases, ["read", "edit", "final"])
        self.assertEqual(len(state.phases), 3)

    def test_unexpected_tool_inventory_is_rejected(self):
        state = State()
        payload = self.payload()
        payload["tools"].append({"type": "function", "function": {"name": "shell", "parameters": {}}})
        status, result = state.handle(payload, self.headers())
        self.assertEqual(status, 400)
        self.assertEqual(result["error"]["message"], "unexpected_tool_inventory")

    def test_synthetic_canary_must_not_reach_mock_provider(self):
        state = State()
        payload = self.payload()
        payload["messages"][0]["content"] = CANARY
        status, result = state.handle(payload, self.headers())
        self.assertEqual(status, 400)
        self.assertEqual(result["error"]["message"], "sensitive_marker_detected")

    def test_authentication_headers_are_rejected(self):
        state = State()
        status, result = state.handle(self.payload(), self.headers(Authorization="Bearer synthetic"))
        self.assertEqual(status, 400)
        self.assertEqual(result["error"]["message"], "unexpected_auth_header")
        self.assertTrue(state.authorization_seen)

    def test_more_than_two_tool_results_are_rejected(self):
        state = State()
        status, result = state.handle(self.payload(3), self.headers())
        self.assertEqual(status, 400)
        self.assertEqual(result["error"]["message"], "request_sequence_invalid")

    def test_out_of_order_and_excess_requests_are_rejected(self):
        state = State()
        status, result = state.handle(self.payload(2), self.headers())
        self.assertEqual(status, 400)
        self.assertEqual(result["error"]["message"], "request_sequence_invalid")
        self.assertEqual(state.phases, [])
        for count in range(3):
            status, _ = state.handle(self.payload(count), self.headers())
            self.assertEqual(status, 200)
        status, result = state.handle(self.payload(0), self.headers())
        self.assertEqual(status, 400)
        self.assertEqual(result["error"]["message"], "request_sequence_invalid")
        self.assertEqual(len(state.phases), 3)

    def test_system_config_registers_local_provider_and_limits_scope(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        config = json.loads((root / ".github/opencode-mock-system-config.json").read_text())
        self.assertEqual(config["model"], "openfooty-local/mock-model")
        self.assertEqual(set(config["providers"]), {"openfooty-local"})
        provider = config["providers"]["openfooty-local"]
        self.assertEqual(provider["package"], "@opencode/ai/providers/openai/chat")
        self.assertEqual(provider["settings"]["baseURL"], "http://127.0.0.1:8765/v1")
        model = provider["models"]["mock-model"]
        self.assertEqual(model["name"], "OpenFooty deterministic mock model")
        self.assertIs(model["capabilities"]["tools"], True)
        self.assertNotIn("apiKey", model.get("settings", {}))
        policies = {(item["action"], item["resource"], item["effect"]) for item in config["policies"]}
        self.assertIn(("provider.use", "*", "deny"), policies)
        self.assertIn(("provider.use", "openfooty-local", "allow"), policies)
        self.assertIn(("tool.use", "*", "deny"), policies)
        self.assertIn(("tool.use", "read:/workspace/*", "allow"), policies)
        self.assertIn(("tool.use", "edit:/workspace/*", "allow"), policies)
        self.assertIn(("plugin.use", "*", "deny"), policies)
        self.assertIn(("plugin.use", "opencode.models.dev", "allow"), policies)
        plugin_allows = {
            item["resource"]
            for item in config["policies"]
            if item["action"] == "plugin.use" and item["effect"] == "allow"
        }
        self.assertEqual(plugin_allows, {"opencode.models.dev"})
        for action in ("mcp.use", "skill.use", "websearch.use", "integration.connect", "integration.use"):
            self.assertIn((action, "*", "deny"), policies)

    def test_debug_config_parser_reports_materialized_providers(self):
        from scripts.opencode_mock_acceptance import parse_debug_config_providers
        materialized = json.dumps([
            {"type": "document", "info": {"providers": {"openfooty-local": {"models": {"mock-model": {}}}}}},
        ]).encode()
        self.assertEqual(parse_debug_config_providers(materialized), (["openfooty-local"], ["mock-model"]))
        dropped = json.dumps([
            {"type": "document", "info": {"providers": {}}},
            {"type": "directory"},
        ]).encode()
        self.assertEqual(parse_debug_config_providers(dropped), ([], []))
        self.assertEqual(parse_debug_config_providers(b"not json"), ([], []))

    def test_host_side_diagnostics_redact_both_streams_and_delete_raw_files(self):
        from scripts.opencode_mock_diagnostics import sanitize_report
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            report = root / "report.json"
            stdout = root / "stdout.raw"
            stderr = root / "stderr.raw"
            report.write_text(json.dumps({"status": "failed"}))
            stdout.write_text("ERROR token=ghp_abcdefghijklmnopqrstuvwxyz123456 path=/home/runner/work/private.txt")
            stderr.write_text("FATAL Bearer synthetic-secret at /workspace/private/app.py")
            safe = sanitize_report(report, stdout, stderr)
            self.assertTrue(safe["diagnostics_sanitized"])
            self.assertIn("[REDACTED]", safe["opencode_stdout_tail"])
            self.assertIn("[PATH]", safe["opencode_stdout_tail"])
            self.assertIn("[REDACTED]", safe["opencode_stderr_tail"])
            self.assertIn("[PATH]", safe["opencode_stderr_tail"])
            self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz123456", report.read_text())
            self.assertNotIn("synthetic-secret", report.read_text())
            self.assertFalse(stdout.exists())
            self.assertFalse(stderr.exists())

    def test_execution_workflow_keeps_harness_outside_opencode_container(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        workflow = (root / ".github/workflows/opencode-mock-inference-acceptance.yml").read_text()
        triggers = workflow.split("permissions:", 1)[0]
        self.assertIn("workflow_dispatch:", triggers)
        self.assertNotIn("pull_request:", triggers)
        self.assertNotIn("schedule:", triggers)
        self.assertIn("confirm_mock_only", triggers)
        self.assertIn("confirm_no_provider_calls", triggers)
        self.assertIn("image_build_run_id", triggers)
        self.assertIn("run-id: ${{ inputs.image_build_run_id }}", workflow)
        self.assertNotIn("run-id: 48534662219", workflow)
        # A branch dispatch must exercise that branch's config/scripts.
        self.assertIn("ref: ${{ github.ref_name }}", workflow)
        self.assertNotIn("ref: main", workflow)
        self.assertIn("inputs.confirm_mock_only == true && inputs.confirm_no_provider_calls == true", workflow)
        self.assertIn("python scripts/opencode_mock_acceptance.py", workflow)
        harness = (root / "scripts/opencode_mock_acceptance.py").read_text()
        self.assertIn('"--network", "none"', harness)
        self.assertIn('"--network", f"container:{server_name}"', harness)
        self.assertIn('"--entrypoint", "/usr/local/bin/opencode"', harness)
        self.assertIn("'debug', 'config'", harness)
        self.assertIn("debug_bootstrap", harness)
        self.assertIn("shutil.copyfile(source, target)", harness)
        self.assertIn("OPENCODE_CONFIG=/tmp/opencode-debug/opencode.json", harness)
        self.assertIn("XDG_CONFIG_HOME=/tmp/opencode-debug-xdg", harness)
        self.assertIn('"models", "--standalone"', harness)
        self.assertIn('report["registry_model_inventory_exit_code"]', harness)
        self.assertIn('report["registry_selected_model_available"]', harness)
        self.assertIn("activation_deadline = time.monotonic() + 20", harness)
        self.assertIn("while time.monotonic() < activation_deadline:", harness)
        self.assertIn("if p.poll() is not None:", harness)
        self.assertIn("candidate_payload = json.loads(response.read().decode(\"utf-8\"))", harness)
        self.assertIn("plugin_payload = candidate_payload", harness)
        self.assertIn("except urllib.error.HTTPError as exc:", harness)
        self.assertIn("except json.JSONDecodeError:", harness)
        self.assertIn("keep the previous valid payload", harness)
        self.assertIn("models_dev_plugin_seen", harness)
        self.assertIn("plugin_http_status = response.status", harness)
        self.assertIn('"http_status": plugin_http_status if path == "/api/plugin" and plugin_payload is not None else response.status', harness)
        self.assertIn("def summarize_data(payload):", harness)
        self.assertIn('summary["data_count"] = len(data)', harness)
        self.assertIn('("id", "name", "status", "source", "error", "type")', harness)
        self.assertIn('report["debug_config_exit_code"]', harness)
        self.assertIn('report["debug_config_mentions_opencode"]', harness)
        self.assertIn('report["debug_config_mentions_trusted_file"]', harness)
        self.assertIn('report["debug_config_provider_materialized"]', harness)
        self.assertIn('parse_debug_config_providers(debug_config.stdout)', harness)
        self.assertIn('trusted_config_provider_not_materialized', harness)
        self.assertIn('opencode_provider_not_registered', harness)
        self.assertIn('debug_config_output = debug_config.stdout + b"\\n" + debug_config.stderr', harness)
        self.assertIn('stdout_path.open("ab")', harness)
        self.assertIn('stderr_path.open("ab")', harness)
        self.assertIn('dst=/tmp/opencode,readonly', harness)
        self.assertIn('XDG_CONFIG_HOME=/tmp', harness)
        self.assertIn('OPENCODE_CONFIG=/tmp/opencode/opencode.json', harness)
        self.assertIn('XDG_CACHE_HOME=/tmp/opencode-cache', harness)
        self.assertIn('XDG_DATA_HOME=/tmp/opencode-data', harness)
        self.assertNotIn("OPENCODE_DISABLE_MODELS_FETCH=", harness)
        self.assertIn('"docker", "inspect", "--format", "{{.HostConfig.NetworkMode}}"', harness)
        self.assertIn('if network_mode != b"none":', harness)
        self.assertIn('"--network", f"container:{server_name}"', harness)
        self.assertIn("Network isolation is enforced below at the Docker", harness)
        self.assertNotIn('XDG_CACHE_HOME=/tmp"', harness)
        self.assertNotIn('XDG_DATA_HOME=/tmp"', harness)
        self.assertIn("documented XDG global config location", harness)
        self.assertNotIn('dst=/workspace/opencode.json', harness)
        self.assertNotIn("project_config_path", harness)
        self.assertIn("'debug', 'config'", harness)
        self.assertIn("debug_bootstrap", harness)
        self.assertIn("shutil.copyfile(source, target)", harness)
        self.assertIn("OPENCODE_CONFIG=/tmp/opencode-debug/opencode.json", harness)
        self.assertIn("XDG_CONFIG_HOME=/tmp/opencode-debug-xdg", harness)
        self.assertIn('report["debug_config_exit_code"]', harness)
        self.assertIn('report["debug_config_mentions_opencode"]', harness)
        self.assertIn('report["debug_config_mentions_trusted_file"]', harness)
        self.assertIn('report["debug_config_provider_materialized"]', harness)
        self.assertIn('parse_debug_config_providers(debug_config.stdout)', harness)
        self.assertIn('trusted_config_provider_not_materialized', harness)
        self.assertIn('opencode_provider_not_registered', harness)
        self.assertIn('stdout_path.open("ab")', harness)
        self.assertIn('stderr_path.open("ab")', harness)
        self.assertIn('dst=/tmp/opencode,readonly', harness)
        self.assertIn('XDG_CONFIG_HOME=/tmp', harness)
        self.assertIn('OPENCODE_CONFIG=/tmp/opencode/opencode.json', harness)
        self.assertIn('XDG_CACHE_HOME=/tmp/opencode-cache', harness)
        self.assertIn('XDG_DATA_HOME=/tmp/opencode-data', harness)
        self.assertNotIn('XDG_CACHE_HOME=/tmp"', harness)
        self.assertNotIn('XDG_DATA_HOME=/tmp"', harness)
        self.assertIn("documented XDG global config location", harness)
        self.assertNotIn('dst=/workspace/opencode.json', harness)
        self.assertNotIn("project_config_path", harness)
        self.assertIn('report["provider_registry_readiness_source"] = "models_cli_after_plugin_activation"', harness)
        self.assertIn('"run", "--standalone", "--model", "openfooty-local/mock-model"', harness)
        self.assertIn('b\'"providerID": "openfooty-local"\'', harness)
        self.assertIn('b\'"model": "mock-model"\'', harness)
        self.assertIn("completed = run(opencode_command, timeout=120, check=False)", harness)
        self.assertIn("registry_command =", harness)
        self.assertIn('"models", "--standalone"', harness)
        self.assertIn('report["registry_catalog_alias_model_ids"]', harness)
        self.assertIn('"--read-only"', harness)
        self.assertIn('"--cap-drop", "ALL"', harness)
        self.assertNotIn("opencode_mock_acceptance.py,dst=", workflow)
        self.assertIn("opencode_mock_server.py", workflow)
        self.assertIn("scripts/oci_to_docker_archive.py", workflow)
        self.assertIn("docker load --input", workflow)
        self.assertIn("opencode_mock_diagnostics.py", workflow)
        self.assertIn("--stdout", workflow)
        self.assertIn("--stderr", workflow)
        self.assertIn("stdout_path.unlink", (root / "scripts/opencode_mock_diagnostics.py").read_text())
        self.assertIn("stderr_path.unlink", (root / "scripts/opencode_mock_diagnostics.py").read_text())
        self.assertIn("set +e", workflow)
        self.assertIn("container_exit", workflow)
        self.assertNotIn("secrets.", workflow)
        self.assertNotIn("GITHUB_TOKEN", workflow)


if __name__ == "__main__":
    unittest.main()
