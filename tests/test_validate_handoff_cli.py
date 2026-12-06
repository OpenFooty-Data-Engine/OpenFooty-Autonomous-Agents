import json, os, tempfile, unittest
from unittest.mock import patch
from openfooty_agents.integrations.validate_handoff import main

class ValidateHandoffCliTests(unittest.TestCase):
    def values(self):
        sha = "a" * 40
        return {
            "INPUT_REPOSITORY": "OpenFooty-Data-Engine/football-prediction-app",
            "INPUT_PULL_REQUEST": "25", "INPUT_HEAD_SHA": sha,
            "INPUT_CURRENT_HEAD_SHA": sha,
            "INPUT_CHANGED_FILES": json.dumps(["src/example.py", "tests/test_example.py"]),
        }
    def test_accepts_exact_project_snapshot(self):
        with tempfile.NamedTemporaryFile(mode="w+", delete=True) as output:
            with patch.dict(os.environ, {**self.values(), "GITHUB_OUTPUT": output.name}):
                self.assertEqual(main(), 0)
            output.seek(0)
            self.assertIn("validated=true", output.read())
    def test_rejects_stale_head_sha(self):
        values = self.values(); values["INPUT_CURRENT_HEAD_SHA"] = "b" * 40
        with patch.dict(os.environ, values): self.assertEqual(main(), 1)
    def test_rejects_unapproved_repository_and_malformed_file_list(self):
        values = self.values(); values["INPUT_REPOSITORY"] = "someone/else"
        with patch.dict(os.environ, values): self.assertEqual(main(), 1)
        values = self.values(); values["INPUT_CHANGED_FILES"] = '{"not":"an array"}'
        with patch.dict(os.environ, values): self.assertEqual(main(), 1)

if __name__ == "__main__":
    unittest.main()
