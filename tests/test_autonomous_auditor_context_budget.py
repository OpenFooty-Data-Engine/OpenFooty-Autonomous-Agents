import base64
import unittest

from openfooty_agents.coordinator.autonomous_auditor import (
    _MAX_AUDITOR_CONTEXT_BYTES,
    _fetch_current_file_context,
)


HEAD = "a" * 40


class ContextAPI:
    def __init__(self, files):
        self.files = files

    def get(self, path):
        filename = path.split("/contents/", 1)[1].split("?ref=", 1)[0]
        content = self.files[filename]
        return {
            "encoding": "base64",
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
        }


class AuditorContextBudgetTests(unittest.TestCase):
    def test_large_changed_files_are_excerpted_around_diff_hunks(self):
        lines = [f"line {number:04d} " + ("context " * 8) for number in range(1, 1801)]
        source = "\n".join(lines)
        files = [{
            "filename": "openfooty_agents/large_module.py",
            "status": "modified",
            "patch": "@@ -900,1 +900,1 @@\n-before\n+after",
        }]
        contexts = _fetch_current_file_context(
            ContextAPI({"openfooty_agents/large_module.py": source}),
            "owner/repo", files, HEAD,
        )
        self.assertEqual(len(contexts), 1)
        context = contexts[0]
        self.assertEqual(context["status"], "excerpted")
        self.assertFalse(context["complete"])
        self.assertIn([876, 924], context["line_ranges"])
        self.assertIn("900: line 0900", context["content"])
        self.assertNotIn("line 0001", context["content"])
        self.assertLessEqual(len(context["content"].encode("utf-8")), 12_000)

    def test_many_large_files_stay_within_shared_context_budget(self):
        sources = {}
        files = []
        for index in range(20):
            path = f"src/module_{index}.py"
            sources[path] = "\n".join(
                f"line {number:04d} " + ("payload " * 12)
                for number in range(1, 400)
            )
            files.append({
                "filename": path, "status": "modified",
                "patch": "@@ -200,1 +200,1 @@\n-before\n+after",
            })
        contexts = _fetch_current_file_context(
            ContextAPI(sources), "owner/repo", files, HEAD,
        )
        total = sum(len(item.get("content", "").encode("utf-8")) for item in contexts)
        self.assertEqual(len(contexts), 20)
        self.assertLessEqual(total, _MAX_AUDITOR_CONTEXT_BYTES)
        self.assertTrue(all(item["status"] == "excerpted" for item in contexts))
        self.assertTrue(all(item["complete"] is False for item in contexts))

    def test_small_file_keeps_complete_exact_head_context(self):
        source = "def changed():\n    return True\n"
        contexts = _fetch_current_file_context(
            ContextAPI({"src/small.py": source}),
            "owner/repo",
            [{"filename": "src/small.py", "status": "modified", "patch": "@@ -1,1 +1,1 @@\n-old\n+new"}],
            HEAD,
        )
        self.assertEqual(contexts[0]["status"], "present")
        self.assertTrue(contexts[0]["complete"])
        self.assertEqual(contexts[0]["content"], source)


if __name__ == "__main__":
    unittest.main()
