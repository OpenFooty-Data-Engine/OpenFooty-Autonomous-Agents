import unittest
from pathlib import Path
import tempfile

from openfooty_agents.policies.access_policy import (
    APP_PROFILE, ENGINE_PROFILE, SANDBOX_PROFILE, parse_targets, requires_owner_signoff,
    safe_relative, safe_target, resolve_scoped_path,
)


class AccessPolicyProfileTests(unittest.TestCase):
    def test_sandbox_profile_allows_only_the_single_disposable_test_file(self):
        self.assertTrue(safe_relative("tests/test_agent_sandbox.py", SANDBOX_PROFILE))
        self.assertFalse(safe_relative("tests/test_other.py", SANDBOX_PROFILE))
        self.assertFalse(safe_relative("README.md", SANDBOX_PROFILE))
        self.assertFalse(safe_relative(".github/workflows/ci.yml", SANDBOX_PROFILE))
        self.assertFalse(safe_relative("src/production.py", SANDBOX_PROFILE))
        self.assertFalse(safe_relative(["tests/test_agent_sandbox.py"], SANDBOX_PROFILE))

    def test_common_safe_paths_are_allowed_in_both_projects(self):
        for profile in (APP_PROFILE, ENGINE_PROFILE):
            self.assertTrue(safe_relative("src/example.py", profile))
            self.assertTrue(safe_relative("tests/test_example.py", profile))
            self.assertFalse(safe_relative("../outside.py", profile))
            self.assertFalse(safe_relative(".env", profile))
            self.assertFalse(safe_relative("data/raw.csv", profile))
            self.assertFalse(safe_relative("requirements.txt", profile))

    def test_cloud_agent_allowlists_preserve_project_differences(self):
        self.assertTrue(safe_relative("scripts/cloud_agent/auto_merge_pr.py", APP_PROFILE))
        self.assertFalse(safe_relative("scripts/cloud_agent/auto_merge_pr.py", ENGINE_PROFILE))
        self.assertTrue(safe_relative("scripts/cloud_agent/patch_agent.py", ENGINE_PROFILE))
        self.assertFalse(safe_relative("scripts/cloud_agent/publish_pr.py", APP_PROFILE))

    def test_workflows_are_project_targets_but_always_require_owner_signoff(self):
        for profile in (APP_PROFILE, ENGINE_PROFILE):
            path = ".github/workflows/ordinary-ci.yml"
            self.assertTrue(safe_target("project", path, profile))
            self.assertTrue(requires_owner_signoff((path,), profile))
            self.assertFalse(safe_target("project", ".github/workflows/cloud-ai-agent-pr-only.yml", profile))

    def test_app_only_owner_signoff_paths_are_preserved(self):
        self.assertTrue(requires_owner_signoff(("scripts/retry_quota_detection.py",), APP_PROFILE))
        self.assertFalse(requires_owner_signoff(("scripts/retry_quota_detection.py",), ENGINE_PROFILE))
        self.assertTrue(requires_owner_signoff(("docs/verification/report.md",), APP_PROFILE))
        self.assertFalse(requires_owner_signoff(("docs/verification/report.md",), ENGINE_PROFILE))

    def test_test_only_mode_is_narrow_and_bounded(self):
        self.assertTrue(safe_target("test_only", "tests/test_example.py", APP_PROFILE))
        self.assertFalse(safe_target("test_only", "src/example.py", APP_PROFILE))
        self.assertFalse(safe_target("test_only", ".github/workflows/ci.yml", APP_PROFILE))
        self.assertEqual(
            parse_targets("tests/test_a.py,tests/test_b.py", "test_only", APP_PROFILE),
            ["tests/test_a.py", "tests/test_b.py"],
        )
        with self.assertRaises(ValueError):
            parse_targets("tests/test_a.py,tests/test_a.py", "test_only", APP_PROFILE)
        with self.assertRaises(ValueError):
            parse_targets(",".join(f"tests/test_{i}.py" for i in range(6)), "test_only", APP_PROFILE)

    def test_scoped_path_resolution_rejects_symlinked_files_and_parent_directories(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as outside:
            root = Path(directory)
            outside_root = Path(outside)
            (outside_root / "test_agent_sandbox.py").write_text("SECRET = True\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_agent_sandbox.py").write_text("SAFE = True\n", encoding="utf-8")
            resolved = resolve_scoped_path(root, "tests/test_agent_sandbox.py", SANDBOX_PROFILE)
            self.assertEqual(resolved.read_text(encoding="utf-8"), "SAFE = True\n")

            (root / "tests" / "test_agent_sandbox.py").unlink()
            (root / "tests" / "test_agent_sandbox.py").symlink_to(outside_root / "test_agent_sandbox.py")
            with self.assertRaises(ValueError):
                resolve_scoped_path(root, "tests/test_agent_sandbox.py", SANDBOX_PROFILE)

            (root / "tests" / "test_agent_sandbox.py").unlink()
            (root / "tests").rmdir()
            (root / "tests").symlink_to(outside_root, target_is_directory=True)
            with self.assertRaises(ValueError):
                resolve_scoped_path(root, "tests/test_agent_sandbox.py", SANDBOX_PROFILE)

    def test_unknown_modes_and_empty_lists_fail_closed(self):
        with self.assertRaises(ValueError):
            parse_targets("", "project", ENGINE_PROFILE)
        with self.assertRaises(ValueError):
            parse_targets("src/example.py", "admin", ENGINE_PROFILE)


if __name__ == "__main__":
    unittest.main()
