import json
from pathlib import Path
import tempfile
import unittest
import subprocess

from openfooty_agents.recon.scanner import scan_repository


class RepositoryReconnaissanceTests(unittest.TestCase):
    def test_scan_inventories_project_and_instructions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "README.md").write_text("# Example project\n", encoding="utf-8")
            (root / "AGENTS.md").write_text("Run focused tests before proposing changes.\n", encoding="utf-8")
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_example.py").write_text("assert True\n", encoding="utf-8")
            report = scan_repository(root)
            self.assertIn(".github/workflows/ci.yml", report["workflow_files"])
            self.assertIn("tests/test_example.py", report["test_paths"])
            self.assertIn("AGENTS.md", report["agent_instruction_files"])
            self.assertIn("Run focused tests", report["safe_project_context"]["AGENTS.md"])
            self.assertEqual(len(report["scan_id"]), 64)

    def test_secret_contents_are_never_read(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text("API_KEY=must-not-appear", encoding="utf-8")
            (root / "config").mkdir()
            (root / "config" / "credentials.json").write_text('{"token":"must-not-appear"}', encoding="utf-8")
            report = scan_repository(root)
            encoded = json.dumps(report)
            self.assertNotIn("must-not-appear", encoded)
            self.assertGreaterEqual(report["skipped_secret_path_count"], 2)

    def test_excludes_generated_dependency_and_cache_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for folder in (".git", "node_modules", ".venv", "__pycache__"):
                (root / folder).mkdir()
                (root / folder / "ignored.txt").write_text("ignore", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "main.py").write_text("pass\n", encoding="utf-8")
            paths = [item["path"] for item in scan_repository(root)["inventory"]]
            self.assertEqual(paths, ["src/main.py"])



    def test_scan_binds_sanitized_github_repository_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True)
            (root / "README.md").write_text("# Repo\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)
            subprocess.run([
                "git", "-C", str(root), "remote", "add", "origin",
                "https://agent-user:secret-token@github.com/OpenFooty-Data-Engine/football-prediction-app.git",
            ], check=True)
            report = scan_repository(root)
            encoded = json.dumps(report)
            self.assertEqual(report["repository"], "OpenFooty-Data-Engine/football-prediction-app")
            self.assertEqual(len(report["git"]["head_sha"]), 40)
            self.assertNotIn("secret-token", encoded)
            self.assertNotIn("agent-user", encoded)

if __name__ == "__main__":
    unittest.main()


class RemoteHeadLookupTests(unittest.TestCase):
    def _completed(self, stdout="", returncode=0):
        return subprocess.CompletedProcess(args=["git"], returncode=returncode,
                                          stdout=stdout, stderr="")

    def test_resolves_only_the_requested_branch(self):
        from unittest.mock import patch
        from openfooty_agents.coordinator.executor import _remote_head_sha

        output = (
            "1" * 40 + "\trefs/heads/other\n"
            + "a" * 40 + "\trefs/heads/main\n"
        )
        with patch("openfooty_agents.coordinator.executor.subprocess.run",
                   return_value=self._completed(output)) as run:
            self.assertEqual(_remote_head_sha("OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox", "token"), "a" * 40)
        command = run.call_args.args[0]
        self.assertIn("ls-remote", command)
        self.assertIn("refs/heads/main", command)
        self.assertNotIn("clone", command)

    def test_a_failed_lookup_raises_a_checkout_error(self):
        from unittest.mock import patch
        from openfooty_agents.coordinator.executor import _remote_head_sha, RepositoryCheckoutError

        with patch("openfooty_agents.coordinator.executor.subprocess.run",
                   return_value=self._completed("", returncode=2)):
            with self.assertRaises(RepositoryCheckoutError):
                _remote_head_sha("OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox", "token")

    def test_output_without_a_commit_sha_raises(self):
        from unittest.mock import patch
        from openfooty_agents.coordinator.executor import _remote_head_sha, RepositoryCheckoutError

        with patch("openfooty_agents.coordinator.executor.subprocess.run",
                   return_value=self._completed("not-a-sha\trefs/heads/main\n")):
            with self.assertRaises(RepositoryCheckoutError):
                _remote_head_sha("OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox", "token")

    def test_unapproved_repositories_and_refs_are_refused(self):
        from openfooty_agents.coordinator.executor import _remote_head_sha, RepositoryCheckoutError

        with self.assertRaises(RepositoryCheckoutError):
            _remote_head_sha("someone/else", "token")
        with self.assertRaises(RepositoryCheckoutError):
            _remote_head_sha("OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox", "token", ref="../main")
        with self.assertRaises(RepositoryCheckoutError):
            _remote_head_sha("OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox", "")


class ReconnaissanceReuseTests(unittest.TestCase):
    """A run scans each commit once, not once per queued task."""

    REPOSITORY = "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"

    @staticmethod
    def _task(task_id="task-1", repair_pull_request=None, repair_head_sha=""):
        from types import SimpleNamespace
        return SimpleNamespace(
            task_id=task_id, repository=ReconnaissanceReuseTests.REPOSITORY,
            repair_pull_request=repair_pull_request, repair_head_sha=repair_head_sha,
            repair_branch="repair" if repair_pull_request else "",
        )

    def test_the_same_commit_is_scanned_once(self):
        from unittest.mock import patch
        from openfooty_agents.coordinator.production_cycle import _reconnaissance_scanner

        reports: dict = {}
        scanned_reports: dict = {}
        scan_calls = []

        def fake_scan(_checkout):
            scan_calls.append(1)
            return {"scan_id": "s" * 64, "git": {"head_sha": "a" * 40}}

        with patch("openfooty_agents.coordinator.production_cycle._remote_head_sha",
                   return_value="a" * 40), \
             patch("openfooty_agents.coordinator.production_cycle._git_checkout",
                   return_value="a" * 40) as checkout, \
             patch("openfooty_agents.coordinator.production_cycle.scan_repository",
                   side_effect=fake_scan):
            scanner = _reconnaissance_scanner(
                store=object(), read_token="token",
                reconnaissance_reports=reports, scanned_reports=scanned_reports,
            )
            first = scanner(self._task("task-1"))
            second = scanner(self._task("task-2"))

        self.assertEqual(len(scan_calls), 1, "the second task must reuse the report")
        self.assertEqual(checkout.call_count, 1)
        self.assertIs(first, second)
        self.assertEqual(set(reports), {"task-1", "task-2"})

    def test_a_moved_head_is_scanned_again(self):
        from unittest.mock import patch
        from openfooty_agents.coordinator.production_cycle import _reconnaissance_scanner

        reports: dict = {}
        heads = iter(["a" * 40, "b" * 40])
        cloned = iter(["a" * 40, "b" * 40])
        scans = []

        def fake_scan(_checkout):
            scans.append(1)
            return {"scan_id": f"s{len(scans)}" * 32, "git": {"head_sha": "x"}}

        with patch("openfooty_agents.coordinator.production_cycle._remote_head_sha",
                   side_effect=lambda *a, **k: next(heads)), \
             patch("openfooty_agents.coordinator.production_cycle._git_checkout",
                   side_effect=lambda *a, **k: next(cloned)), \
             patch("openfooty_agents.coordinator.production_cycle.scan_repository",
                   side_effect=fake_scan):
            scanner = _reconnaissance_scanner(
                store=object(), read_token="token", reconnaissance_reports=reports,
            )
            first = scanner(self._task("task-1"))
            second = scanner(self._task("task-2"))

        self.assertEqual(len(scans), 2)
        self.assertIsNot(first, second)

    def test_a_deleted_repair_branch_records_a_checkout_failure(self):
        from unittest.mock import Mock, patch
        from openfooty_agents.coordinator.executor import RepositoryCheckoutError
        from openfooty_agents.coordinator.production_cycle import _reconnaissance_scanner

        store = Mock()
        with patch("openfooty_agents.coordinator.production_cycle._remote_head_sha",
                   side_effect=RepositoryCheckoutError("gone")), \
             patch("openfooty_agents.coordinator.production_cycle._record_checkout_failure") as failure:
            scanner = _reconnaissance_scanner(
                store=store, read_token="token", reconnaissance_reports={},
            )
            self.assertIsNone(scanner(self._task("task-1", repair_pull_request=9, repair_head_sha="c" * 40)))
        failure.assert_called_once()

    def test_a_moved_repair_head_is_not_attached_to_the_task(self):
        from unittest.mock import patch
        from openfooty_agents.coordinator.production_cycle import _reconnaissance_scanner

        reports: dict = {}
        with patch("openfooty_agents.coordinator.production_cycle._remote_head_sha",
                   return_value="a" * 40), \
             patch("openfooty_agents.coordinator.production_cycle._git_checkout",
                   return_value="a" * 40), \
             patch("openfooty_agents.coordinator.production_cycle.scan_repository",
                   return_value={"scan_id": "s" * 64}):
            scanner = _reconnaissance_scanner(
                store=object(), read_token="token", reconnaissance_reports=reports,
            )
            report = scanner(self._task("task-1", repair_pull_request=9, repair_head_sha="b" * 40))

        self.assertEqual(report["scan_id"], "s" * 64)
        self.assertEqual(reports, {}, "a moved repair head must not be attached to the task")
