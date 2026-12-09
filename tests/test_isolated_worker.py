from __future__ import annotations

from pathlib import Path
import hashlib
import os
import subprocess
import tempfile
import unittest

from openfooty_agents.execution.isolated_worker import (
    _apply_and_verify_host_patch, build_docker_command, run_isolated_patch,
)
from openfooty_agents.execution.sandbox import ExecutionResult


class IsolatedWorkerCommandTests(unittest.TestCase):
    def test_worker_is_no_network_read_only_root_and_credential_free(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "checkout"
            checkout.mkdir()
            proposal = root / "proposal.json"
            proposal.write_text("{}", encoding="utf-8")
            policy = root / "policy.json"
            policy.write_text("{}", encoding="utf-8")
            command = build_docker_command(
                checkout=checkout, proposal_file=proposal, policy_file=policy,
                expected_base_sha="a" * 40, image="openfooty-agent-executor:test",
                uid=1001, gid=1001,
            )
        self.assertIn("--network", command)
        self.assertEqual(command[command.index("--network") + 1], "none")
        self.assertIn("--read-only", command)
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

    def test_worker_mount_is_a_disposable_copy_not_the_publisher_checkout(self):
        import inspect
        import openfooty_agents.execution.isolated_worker as worker
        source = inspect.getsource(worker.run_isolated_patch)
        self.assertIn("shutil.copytree", source)
        self.assertIn("checkout=isolated_checkout", source)
        self.assertIn("_apply_and_verify_host_patch(", source)
        verifier = inspect.getsource(worker._apply_and_verify_host_patch)
        self.assertIn("result.result_tree_sha", verifier)
        self.assertIn("Container attestation did not match independently verified host patch tree", verifier)

    def _make_patch_fixture(self, root: Path):
        checkout = root / "checkout"
        checkout.mkdir()
        def git(*args):
            return subprocess.run(
                ("git", *args), cwd=checkout, check=True, capture_output=True,
                text=True, env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1"},
            )
        git("init")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "OpenFooty Test")
        target = checkout / "sample.txt"
        target.write_text("before\\n", encoding="utf-8")
        git("add", "sample.txt")
        git("commit", "-m", "base")
        base = git("rev-parse", "HEAD").stdout.strip()
        target.write_text("after\\n", encoding="utf-8")
        git("add", "sample.txt")
        patch = git("diff", "--cached", "--binary").stdout
        tree = git("write-tree").stdout.strip()
        git("reset", "--hard", base)
        return checkout, base, patch, tree

    def test_host_reproduces_and_verifies_container_patch_tree(self):
        # Container-reported hashes are claims until the pristine host reproduces them.
        with tempfile.TemporaryDirectory() as directory:
            checkout, base, patch, tree = self._make_patch_fixture(Path(directory))
            result = ExecutionResult(
                True, ("sample.txt",), (), "", base,
                hashlib.sha256(patch.encode("utf-8")).hexdigest(), tree,
            )
            _apply_and_verify_host_patch(
                checkout=checkout, patch=patch, expected_base_sha=base, result=result,
            )
            self.assertEqual((checkout / "sample.txt").read_text(encoding="utf-8"), "after\\n")
            status = subprocess.run(
                ("git", "status", "--porcelain"), cwd=checkout,
                check=True, capture_output=True, text=True,
            )
            self.assertTrue(status.stdout.startswith("M "))

    def test_host_rejects_forged_tree_attestation_and_restores_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout, base, patch, _ = self._make_patch_fixture(Path(directory))
            result = ExecutionResult(
                True, ("sample.txt",), (), "", base,
                hashlib.sha256(patch.encode("utf-8")).hexdigest(), "0" * 40,
            )
            with self.assertRaisesRegex(RuntimeError, "attestation"):
                _apply_and_verify_host_patch(
                    checkout=checkout, patch=patch, expected_base_sha=base, result=result,
                )
            self.assertEqual((checkout / "sample.txt").read_text(encoding="utf-8"), "before\\n")
            status = subprocess.run(
                ("git", "status", "--porcelain"), cwd=checkout,
                check=True, capture_output=True, text=True,
            )
            self.assertEqual(status.stdout, "")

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
