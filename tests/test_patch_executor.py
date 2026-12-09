import subprocess
import tempfile
import unittest
from pathlib import Path

from openfooty_agents.providers.code_patch import parse_patch_proposal
from openfooty_agents.execution.sandbox import execute_patch_in_checkout, prepare_patch_in_checkout


class PatchExecutionTests(unittest.TestCase):
    def checkout(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        subprocess.run(("git", "init", "-q"), cwd=root, check=True)
        subprocess.run(("git", "config", "user.email", "agent-test@example.invalid"), cwd=root, check=True)
        subprocess.run(("git", "config", "user.name", "Agent Test"), cwd=root, check=True)
        (root / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run(("git", "add", "sample.py"), cwd=root, check=True)
        subprocess.run(("git", "commit", "-qm", "initial"), cwd=root, check=True)
        self.addCleanup(tmp.cleanup)
        return root

    def head_sha(self, root):
        return subprocess.check_output(
            ("git", "rev-parse", "HEAD"), cwd=root, text=True,
        ).strip()

    def proposal(self):
        patch = (
            "diff --git a/sample.py b/sample.py\n"
            "--- a/sample.py\n+++ b/sample.py\n"
            "@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n"
        )
        import json
        return parse_patch_proposal(json.dumps({
            "summary": "Update value", "patch": patch, "tests": ["unit test"]
        }), ["sample.py"])

    def test_applies_scoped_patch_and_runs_trusted_check(self):
        root = self.checkout()
        result = execute_patch_in_checkout(
            self.proposal(), checkout=root, expected_base_sha=self.head_sha(root), allowed_paths=["sample.py"],
            trusted_test_commands=[("python", "-c", "from pathlib import Path; assert 'VALUE = 2' in Path('sample.py').read_text()")],
        )
        self.assertTrue(result.success)
        self.assertEqual(result.changed_paths, ("sample.py",))
        self.assertEqual(result.base_sha, subprocess.run(
            ("git", "rev-parse", "HEAD"), cwd=root, check=True,
            capture_output=True, text=True,
        ).stdout.strip())
        self.assertEqual(len(result.patch_sha256), 64)
        self.assertEqual(len(result.result_tree_sha), 40)

    def test_rejects_no_op_patch_with_a_distinct_safe_failure(self):
        root = self.checkout()
        patch = (
            "diff --git a/sample.py b/sample.py\n"
            "--- a/sample.py\n+++ b/sample.py\n"
            "@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 1\n"
        )
        import json
        proposal = parse_patch_proposal(json.dumps({
            "summary": "No-op", "patch": patch, "tests": ["No-op guard"]
        }), ["sample.py"])
        result = execute_patch_in_checkout(
            proposal, checkout=root, expected_base_sha=self.head_sha(root),
            allowed_paths=["sample.py"],
            trusted_test_commands=[("python", "-c", "pass")],
        )
        self.assertFalse(result.success)
        self.assertEqual(result.changed_paths, ())
        self.assertEqual(result.failure, "Patch applied no file changes")

    def test_rejects_checkout_that_moved_since_reconnaissance(self):
        root = self.checkout()
        with self.assertRaisesRegex(ValueError, "changed since reconnaissance"):
            execute_patch_in_checkout(
                self.proposal(), checkout=root, expected_base_sha="a" * 40,
                allowed_paths=["sample.py"],
                trusted_test_commands=[("python", "-c", "pass")],
            )

    def test_does_not_report_success_when_test_fails(self):
        root = self.checkout()
        result = execute_patch_in_checkout(
            self.proposal(), checkout=root, expected_base_sha=self.head_sha(root), allowed_paths=["sample.py"],
            trusted_test_commands=[("python", "-c", "raise SystemExit(3)")],
        )
        self.assertFalse(result.success)
        self.assertIn("failed", result.failure)

    def test_rejects_test_commands_that_modify_the_checkout(self):
        root = self.checkout()
        result = execute_patch_in_checkout(
            self.proposal(), checkout=root, expected_base_sha=self.head_sha(root), allowed_paths=["sample.py"],
            trusted_test_commands=[("python", "-c", "from pathlib import Path; Path('sample.py').write_text('tampered')")],
        )
        self.assertFalse(result.success)
        self.assertIn("modified", result.failure)

    def test_prevents_python_bytecode_from_dirtying_checkout(self):
        root = self.checkout()
        result = execute_patch_in_checkout(
            self.proposal(), checkout=root, expected_base_sha=self.head_sha(root),
            allowed_paths=["sample.py"],
            trusted_test_commands=[("python", "-c", "import sample")],
        )
        self.assertTrue(result.success)
        self.assertFalse((root / "__pycache__").exists())

    def test_rejects_symlinked_patch_parent_before_host_application(self):
        root = self.checkout()
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        outside_file = outside / "test_agent_sandbox.py"
        outside_file.write_text("VALUE = 1\n", encoding="utf-8")
        (root / "tests").symlink_to(outside, target_is_directory=True)
        import json
        original = self.proposal()
        patch = original.patch.replace("sample.py", "tests/test_agent_sandbox.py")
        proposal = parse_patch_proposal(json.dumps({
            "summary": original.summary, "patch": patch, "tests": list(original.tests),
        }), ["tests/test_agent_sandbox.py"])
        result = prepare_patch_in_checkout(
            proposal, checkout=root, expected_base_sha=self.head_sha(root),
            allowed_paths=["tests/test_agent_sandbox.py"],
        )
        self.assertFalse(result.success)
        self.assertIn("symbolic link", result.failure)
        self.assertEqual(outside_file.read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_rejects_tests_that_stage_tampered_file_contents(self):
        root = self.checkout()
        result = execute_patch_in_checkout(
            self.proposal(), checkout=root, expected_base_sha=self.head_sha(root), allowed_paths=["sample.py"],
            trusted_test_commands=[(
                "python", "-c",
                "from pathlib import Path; import subprocess; Path('sample.py').write_text('VALUE = 3'); subprocess.run(['git', 'add', 'sample.py'], check=True)",
            )],
        )
        self.assertFalse(result.success)
        self.assertIn("modified the prepared checkout", result.failure)

    def test_rejects_working_tree_tampering_hidden_with_assume_unchanged(self):
        root = self.checkout()
        result = execute_patch_in_checkout(
            self.proposal(), checkout=root, expected_base_sha=self.head_sha(root),
            allowed_paths=["sample.py"],
            trusted_test_commands=[(
                "python", "-c",
                "from pathlib import Path; import subprocess; "
                "Path('sample.py').write_text('VALUE = 3'); "
                "subprocess.run(['git', 'update-index', '--assume-unchanged', 'sample.py'], check=True)",
            )],
        )
        self.assertFalse(result.success)
        self.assertIn("modified the prepared checkout", result.failure)

    def test_requires_trusted_test_command(self):
        root = self.checkout()
        result = execute_patch_in_checkout(
            self.proposal(), checkout=root, expected_base_sha=self.head_sha(root), allowed_paths=["sample.py"],
            trusted_test_commands=[],
        )
        self.assertFalse(result.success)


if __name__ == "__main__":
    unittest.main()
