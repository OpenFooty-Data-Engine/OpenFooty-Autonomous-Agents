import base64
import unittest

from openfooty_agents.coordinator.autonomous_auditor import (
    _MAX_AUDITOR_CONTEXT_BYTES,
    _MAX_AUDITOR_CONTEXT_FILE_BYTES,
    _enclosing_block,
    _excerpt_current_file,
    _fetch_current_file_context,
    _partition_review_files,
    _prompt,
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
        self.assertLessEqual(
            len(context["content"].encode("utf-8")), _MAX_AUDITOR_CONTEXT_FILE_BYTES,
        )

    def test_an_ordinary_module_is_delivered_whole(self):
        # A 14 KB module is a normal changed file here; the reviewer must see all
        # of it rather than an excerpt it has to guess about.
        source = "\n".join(
            f"def handler_{number}(): return {number}" for number in range(1, 501)
        )
        self.assertGreater(len(source.encode("utf-8")), 12_000)
        self.assertLessEqual(len(source.encode("utf-8")), _MAX_AUDITOR_CONTEXT_FILE_BYTES)
        files = [{
            "filename": "openfooty_agents/module.py",
            "status": "modified",
            "patch": "@@ -1,1 +1,1 @@\n-def handler_1(): return 0\n+def handler_1(): return 1",
        }]
        contexts = _fetch_current_file_context(
            ContextAPI({"openfooty_agents/module.py": source}), "owner/repo", files, HEAD,
        )
        self.assertEqual(contexts[0]["status"], "present")
        self.assertTrue(contexts[0]["complete"])
        self.assertEqual(contexts[0]["content"], source)

    def test_enclosing_block_stops_at_the_function_body(self):
        lines = ["def a():", "    x = 1", "", "def b():", "    y = 2", "", "TOP = 3"]
        self.assertEqual(_enclosing_block(lines, 2, 2), (1, 2))
        self.assertEqual(_enclosing_block(lines, 5, 5), (4, 5))
        self.assertEqual(_enclosing_block(lines, 7, 7), (7, 7))

    def test_excerpt_covers_the_whole_enclosing_function(self):
        lines = ["import os", "", "def handler(value):"]
        lines += [f"    step_{number} = {number}" for number in range(1, 60)]
        lines += ["    return step_1", "", "def other():", "    return 1"]
        patch = "@@ -30,1 +30,1 @@\n-    step_27 = 26\n+    step_27 = 27"
        excerpt, ranges = _excerpt_current_file("\n".join(lines), patch, 100_000)
        (start, end), = ranges
        self.assertLessEqual(start, 3)
        self.assertGreaterEqual(end, 63)
        self.assertIn("3: def handler(value):", excerpt)
        self.assertIn("63:     return step_1", excerpt)

    def test_an_enclosing_block_that_cannot_fit_falls_back_to_the_hunks(self):
        lines = ["def big():"]
        lines += [f"    value_{number} = {number} " + "padding " * 20 for number in range(1, 800)]
        patch = "@@ -400,1 +400,1 @@\n-    value_399 = 399\n+    value_400 = 400"
        excerpt, ranges = _excerpt_current_file("\n".join(lines), patch, 4000)
        (start, end), = ranges
        self.assertGreater(start, 1)
        self.assertLess(start, 400)
        self.assertGreater(end, 400)
        self.assertLessEqual(len(excerpt.encode("utf-8")), 4000)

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


    def test_large_pull_request_diff_is_partitioned_without_dropping_files(self):
        files = [
            {"filename": f"src/module_{index}.py", "patch": "+" + ("x" * 9_000)}
            for index in range(5)
        ]
        batches = _partition_review_files(files)
        self.assertEqual([len(batch) for batch in batches], [2, 2, 1])
        self.assertEqual(
            [item["filename"] for batch in batches for item in batch],
            [item["filename"] for item in files],
        )
        self.assertTrue(all(
            sum(len(item["patch"].encode("utf-8")) for item in batch) <= 24_000
            for batch in batches
        ))

    def test_a_batch_context_does_not_spend_another_batch_budget(self):
        big = "\n".join(f"def handler_{number}(): return {number}" for number in range(1, 700))
        others = {f"docs/note_{index}.md": "note text " * 1_000 for index in range(11)}
        files = [{"filename": "openfooty_agents/big.py", "status": "added", "patch": "+x"}]
        files += [
            {"filename": name, "status": "added", "patch": "+x"} for name in others
        ]
        api = ContextAPI({**others, "openfooty_agents/big.py": big})
        whole = _fetch_current_file_context(api, "owner/repo", files, HEAD)
        big_entry = next(item for item in whole if item["path"] == "openfooty_agents/big.py")
        self.assertFalse(big_entry["complete"])
        alone = _fetch_current_file_context(api, "owner/repo", files[:1], HEAD)
        self.assertTrue(alone[0]["complete"])
        self.assertEqual(alone[0]["content"], big)

    def test_review_request_carries_only_its_own_batch_context(self):
        files = [
            {"filename": "src/first.py", "patch": "+" + ("x" * 9_000)},
            {"filename": "src/second.py", "patch": "+" + ("y" * 9_000)},
        ]
        batches = _partition_review_files(files)
        self.assertEqual([len(batch) for batch in batches], [2])
        contexts = [
            {"path": "src/first.py", "content": "first"},
            {"path": "src/second.py", "content": "second"},
            {"path": "src/unrelated.py", "content": "unrelated"},
        ]
        prompt = _prompt(
            {"number": 1}, batches[0], "a" * 40, contexts,
            {"batch": 1, "batch_count": 1},
        )
        self.assertIn("first", prompt)
        self.assertIn("second", prompt)
        self.assertNotIn("unrelated", prompt)

    def test_a_batch_only_carries_context_for_its_own_files(self):
        files = [
            {"filename": "src/one.py", "patch": "+" + ("x" * 9_000)},
            {"filename": "src/two.py", "patch": "+" + ("y" * 9_000)},
            {"filename": "src/three.py", "patch": "+" + ("z" * 9_000)},
        ]
        batches = _partition_review_files(files)
        self.assertEqual([len(batch) for batch in batches], [2, 1])
        contexts = [{"path": item["filename"], "content": item["filename"]} for item in files]
        second = _prompt(
            {"number": 1}, batches[1], "a" * 40, contexts,
            {"batch": 2, "batch_count": 2},
        )
        self.assertIn("src/three.py", second)
        self.assertNotIn("src/one.py", second)

    def test_single_oversized_file_fails_closed_instead_of_truncating(self):
        files = [{"filename": "src/huge.py", "patch": "+" + ("x" * 48_000)}]
        with self.assertRaisesRegex(ValueError, "auditor_single_file_exceeds_review_budget"):
            _partition_review_files(files)

    def test_missing_or_binary_patch_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "auditor_diff_incomplete_or_binary"):
            _partition_review_files([{"filename": "image.png", "patch": None}])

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
