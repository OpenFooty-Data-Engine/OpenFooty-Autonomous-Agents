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
