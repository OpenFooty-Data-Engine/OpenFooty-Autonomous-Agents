from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from openfooty_agents.execution.isolated_worker import build_docker_command


class IsolatedWorkerCommandTests(unittest.TestCase):
    def test_worker_is_no_network_read_only_root_and_credential_free(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "checkout"
            checkout.mkdir()
            policy = root / "policy.json"
            policy.write_text("{}", encoding="utf-8")
            command = build_docker_command(
                checkout=checkout, policy_file=policy,
                expected_base_sha="a" * 40, image="openfooty-agent-executor:test",
                uid=1001, gid=1001,
            )
        self.assertIn("--network", command)
        self.assertEqual(command[command.index("--network") + 1], "none")
        self.assertIn("--read-only", command)
        workspace_mount = next(item for item in command if "target=/workspace" in item)
        self.assertTrue(workspace_mount.endswith(",readonly"))
        self.assertNotIn("--proposal", command)
        self.assertIn("--cap-drop", command)
        self.assertEqual(command[command.index("--cap-drop") + 1], "ALL")
        self.assertIn("--security-opt", command)
        self.assertEqual(command[command.index("--security-opt") + 1], "no-new-privileges")
        self.assertIn("--pids-limit", command)
        self.assertIn("--memory", command)
        self.assertIn("--cpus", command)
        self.assertNotIn("GITHUB_TOKEN", " ".join(command))
        self.assertNotIn("GEMINI_API_KEY", " ".join(command))
        self.assertNotIn("OPENFOOTY_LEDGER_TOKEN", " ".join(command))

    def test_rejects_invalid_base_sha_and_missing_mounts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "checkout"
            checkout.mkdir()
            proposal = root / "proposal.json"
            proposal.write_text("{}", encoding="utf-8")
            policy = root / "policy.json"
            policy.write_text("{}", encoding="utf-8")
            with self.assertRaises(ValueError):
                build_docker_command(
                    checkout=checkout, proposal_file=proposal, policy_file=policy,
                    expected_base_sha="bad", image="worker", uid=1, gid=1,
                )


if __name__ == "__main__":
    unittest.main()
