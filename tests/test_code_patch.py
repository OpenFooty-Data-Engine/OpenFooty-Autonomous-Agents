import json
import unittest
from openfooty_agents.providers.code_patch import PatchProposalError, parse_patch_proposal
class PatchProposalTests(unittest.TestCase):
    def proposal(self, patch, **extra):
        value = {"summary": "Add a safe change", "patch": patch, "tests": ["Run unit tests"]}
        value.update(extra)
        return json.dumps(value)
    def test_accepts_allowlisted_unified_diff(self):
        patch = "diff --git a/src/example.py b/src/example.py\n--- a/src/example.py\n+++ b/src/example.py\n@@ -1 +1 @@\n-old\n+new\n"
        result = parse_patch_proposal(self.proposal(patch), ["src/example.py"])
        self.assertEqual(result.summary, "Add a safe change")
        self.assertEqual(result.tests, ("Run unit tests",))
    def test_rejects_path_traversal(self):
        with self.assertRaises(PatchProposalError):
            parse_patch_proposal(self.proposal("diff --git a/../secret b/../secret\n"), ["../secret"])
    def test_rejects_unallowlisted_path(self):
        with self.assertRaises(PatchProposalError):
            parse_patch_proposal(self.proposal("diff --git a/src/other.py b/src/other.py\n"), ["src/example.py"])
    def test_rejects_env_file(self):
        with self.assertRaises(PatchProposalError):
            parse_patch_proposal(self.proposal("diff --git a/.env b/.env\n"), [".env"])
    def test_rejects_rename_and_symlink(self):
        with self.assertRaises(PatchProposalError):
            parse_patch_proposal(self.proposal("diff --git a/src/a.py b/src/b.py\n"), ["src/a.py", "src/b.py"])
        with self.assertRaises(PatchProposalError):
            parse_patch_proposal(self.proposal("diff --git a/src/a.py b/src/a.py\nnew file mode 120000\n"), ["src/a.py"])

    def test_rejects_mismatched_marker_and_deletion(self):
        mismatch = "diff --git a/src/a.py b/src/a.py\\n--- a/src/a.py\\n+++ b/other.py\\n"
        with self.assertRaises(PatchProposalError):
            parse_patch_proposal(self.proposal(mismatch), ["src/a.py"])
        deletion = "diff --git a/src/a.py b/src/a.py\\n--- a/src/a.py\\n+++ /dev/null\\n"
        with self.assertRaises(PatchProposalError):
            parse_patch_proposal(self.proposal(deletion), ["src/a.py"])

    def test_rejects_empty_or_excessive_test_descriptions(self):
        patch = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
        with self.assertRaises(PatchProposalError):
            parse_patch_proposal(json.dumps({
                "summary": "A change", "patch": patch, "tests": [],
            }), ["src/a.py"])
        with self.assertRaises(PatchProposalError):
            parse_patch_proposal(json.dumps({
                "summary": "A change", "patch": patch,
                "tests": ["x"] * 21,
            }), ["src/a.py"])
        with self.assertRaises(PatchProposalError):
            parse_patch_proposal(json.dumps({
                "summary": "A change", "patch": patch,
                "tests": ["x" * 1_001],
            }), ["src/a.py"])

    def test_rejects_extra_fields_and_non_json(self):
        patch = "diff --git a/src/a.py b/src/a.py\n"
        with self.assertRaises(PatchProposalError):
            parse_patch_proposal(self.proposal(patch, command="pytest"), ["src/a.py"])
        with self.assertRaises(PatchProposalError):
            parse_patch_proposal("not-json", ["src/a.py"])
if __name__ == "__main__":
    unittest.main()
