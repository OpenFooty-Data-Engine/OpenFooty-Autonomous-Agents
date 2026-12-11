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

    def test_system_config_allows_only_loopback_provider_and_workspace_read_edit(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        config = json.loads((root / ".github/opencode-mock-system-config.json").read_text())
        self.assertEqual(config["model"], "opencode/big-pickle")
        # The pinned runtime did not resolve a newly added model ID; override the existing catalog entry so model resolution
        # cannot depend on alias materialization in the active registry.
        provider = config["providers"]["opencode"]
        self.assertNotIn("package", provider)
        self.assertNotIn("canonical", provider)
        model = provider["models"]["big-pickle"]
        self.assertEqual(model["modelID"], "big-pickle")
        self.assertEqual(model["package"], "@opencode/ai/providers/openai-compatible")
        self.assertEqual(model["settings"]["baseURL"], "http://127.0.0.1:8765/v1")
        self.assertEqual(model["body"]["model"], MODEL_ID)
        self.assertIs(model["settings"]["apiKey"], False)
        self.assertNotIn("headers", model)
        self.assertNotIn("env", provider)
        policies = {(item["action"], item["resource"], item["effect"]) for item in config["policies"]}
        self.assertIn(("provider.use", "*", "deny"), policies)
        self.assertIn(("provider.use", "opencode", "allow"), policies)
        self.assertIn(("tool.use", "*", "deny"), policies)
        self.assertIn(("tool.use", "read:/workspace/*", "allow"), policies)
        self.assertIn(("tool.use", "edit:/workspace/*", "allow"), policies)
        for action in ("mcp.use", "skill.use", "plugin.use", "websearch.use", "integration.connect", "integration.use"):
            self.assertIn((action, "*", "deny"), policies)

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
        self.assertIn("inputs.confirm_mock_only == true && inputs.confirm_no_provider_calls == true", workflow)
        self.assertIn("python scripts/opencode_mock_acceptance.py", workflow)
        harness = (root / "scripts/opencode_mock_acceptance.py").read_text()
        self.assertIn('"--network", "none"', harness)
        self.assertIn('"--network", f"container:{server_name}"', harness)
        self.assertIn('"--entrypoint", "/usr/local/bin/opencode"', harness)
        self.assertIn("'debug', 'config'", harness)
        self.assertIn('debug_bootstrap', harness)
        self.assertIn("shutil.copyfile(source, target)", harness)
        self.assertIn("OPENCODE_CONFIG=/tmp/opencode-debug/opencode.json", harness)
        self.assertIn("XDG_CONFIG_HOME=/tmp/opencode-debug-xdg", harness)
        self.assertIn("Session creation", harness)
        self.assertIn("Plugin.awaitActivation", harness)
        self.assertIn('report["debug_config_exit_code"]', harness)
        self.assertIn('report["debug_config_mentions_opencode"]', harness)
        self.assertIn('report["debug_config_mentions_trusted_file"]', harness)
        self.assertIn('debug_config_output = debug_config.stdout + b"\\n" + debug_config.stderr', harness)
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
        self.assertNotIn('project_config_path', harness)
        self.assertIn('report["provider_model_preflight_gate_skipped"] = True', harness)
        self.assertIn("'debug', 'config'", harness)
        self.assertIn("debug_bootstrap", harness)
        self.assertIn("shutil.copyfile(source, target)", harness)
        self.assertIn("OPENCODE_CONFIG=/tmp/opencode-debug/opencode.json", harness)
        self.assertIn("XDG_CONFIG_HOME=/tmp/opencode-debug-xdg", harness)
        self.assertIn("Session creation", harness)
        self.assertIn("Plugin.awaitActivation", harness)
        self.assertIn('report["debug_config_exit_code"]', harness)
        self.assertIn('report["debug_config_mentions_opencode"]', harness)
        self.assertIn('report["debug_config_mentions_trusted_file"]', harness)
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
        self.assertNotIn('project_config_path', harness)
        self.assertIn('report["provider_model_preflight_gate_skipped"] = True', harness)
        self.assertIn('report["provider_registry_readiness_source"] = "standalone_session_activation"', harness)
        self.assertIn('"run", "--standalone", "--model", "opencode/big-pickle"', harness)
        self.assertIn("completed = run(opencode_command, timeout=120, check=False)", harness)
        self.assertNotIn("registry_command =", harness)
        self.assertNotIn("opencode_provider_model_not_registered", harness)
        self.assertNotIn("attached_to_warmed_server", harness)
        self.assertNotIn("run(attached_opencode_command, timeout=120, check=False)", harness)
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
