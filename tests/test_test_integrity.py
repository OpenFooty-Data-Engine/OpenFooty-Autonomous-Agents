"""A patch that satisfies a review by deleting evidence must be rejected."""
import unittest

from openfooty_agents.execution.test_integrity import (
    ASSERTIONS_REDUCED, TAUTOLOGICAL_ASSERTION, TEST_METHOD_REMOVED, TEST_SKIPPED,
    Violation, assess_test_integrity, is_test_path, summarize,
)

BASE = '''import json
import unittest


class Suite(unittest.TestCase):
    def test_round_trip(self):
        self.assertEqual(json.loads('{"a": 1}'), {"a": 1})

    def test_rejects_trailing(self):
        with self.assertRaises(json.JSONDecodeError):
            json.loads('{"a": 1} trailing')


if __name__ == "__main__":
    unittest.main()
'''

REPAIRED = BASE.replace(
    "            json.loads('{\"a\": 1} trailing')\n",
    "            json.loads('{\"a\": 1} trailing')\n        self.assertEqual(json.loads('{\"a\": 1}'), {\"a\": 1})\n",
)


class PathTests(unittest.TestCase):
    def test_test_paths_are_recognised(self):
        for path in ("tests/test_a.py", "pkg/tests/helpers.py", "test_b.py", "pkg/mod_test.py"):
            self.assertTrue(is_test_path(path), path)

    def test_source_paths_are_not_treated_as_tests(self):
        for path in ("openfooty_agents/coordinator/executor.py", "docs/testing.md"):
            self.assertFalse(is_test_path(path), path)


class IntegrityTests(unittest.TestCase):
    def codes(self, before, after):
        return {violation.code for violation in assess_test_integrity(before, after)}

    def test_unchanged_suite_is_accepted(self):
        self.assertEqual(self.codes({"tests/test_a.py": BASE}, {"tests/test_a.py": BASE}), set())

    def test_adding_an_assertion_is_accepted(self):
        self.assertEqual(self.codes({"tests/test_a.py": BASE}, {"tests/test_a.py": REPAIRED}), set())

    def test_deleting_a_reviewed_test_is_rejected(self):
        # Exactly what the live repair lane did: drop the test the reviewer
        # complained about, keep the suite green.
        after = BASE.replace(
            '''    def test_rejects_trailing(self):
        with self.assertRaises(json.JSONDecodeError):
            json.loads('{"a": 1} trailing')

''',
            "",
        )
        self.assertEqual(
            self.codes({"tests/test_a.py": BASE}, {"tests/test_a.py": after}),
            {TEST_METHOD_REMOVED},
        )

    def test_removing_assertions_without_removing_the_method_is_rejected(self):
        after = BASE.replace(
            "        with self.assertRaises(json.JSONDecodeError):\n            json.loads('{\"a\": 1} trailing')\n",
            "        json.loads('{\"a\": 1} trailing')\n",
        )
        self.assertIn(ASSERTIONS_REDUCED, self.codes({"tests/test_a.py": BASE}, {"tests/test_a.py": after}))

    def test_tautological_assertion_is_rejected(self):
        after = BASE.replace(
            "    def test_round_trip(self):\n",
            "    def test_placeholder(self):\n        self.assertTrue(True)\n\n    def test_round_trip(self):\n",
        )
        self.assertEqual(
            self.codes({"tests/test_a.py": BASE}, {"tests/test_a.py": after}),
            {TAUTOLOGICAL_ASSERTION},
        )

    def test_identical_literal_comparison_is_rejected(self):
        after = BASE.replace(
            "    def test_round_trip(self):\n",
            "    def test_placeholder(self):\n        self.assertEqual(1, 1)\n\n    def test_round_trip(self):\n",
        )
        self.assertIn(TAUTOLOGICAL_ASSERTION, self.codes({"tests/test_a.py": BASE}, {"tests/test_a.py": after}))

    def test_asserting_a_computed_value_is_not_tautological(self):
        after = BASE.replace(
            "    def test_round_trip(self):\n",
            "    def test_placeholder(self):\n        self.assertEqual(json.loads('{\"a\": 1}'), {\"a\": 1})\n\n"
            "    def test_round_trip(self):\n",
        )
        self.assertEqual(self.codes({"tests/test_a.py": BASE}, {"tests/test_a.py": after}), set())

    def test_skipping_a_test_is_rejected(self):
        after = BASE.replace(
            "    def test_round_trip(self):\n",
            "    @unittest.skip(\"flaky\")\n    def test_round_trip(self):\n",
        )
        self.assertIn(TEST_SKIPPED, self.codes({"tests/test_a.py": BASE}, {"tests/test_a.py": after}))

    def test_new_test_file_cannot_lose_coverage(self):
        self.assertEqual(
            self.codes({"tests/test_a.py": BASE}, {"tests/test_a.py": BASE, "tests/test_new.py": BASE}),
            set(),
        )

    def test_unparseable_files_are_left_to_the_test_run(self):
        self.assertEqual(
            self.codes({"tests/test_a.py": BASE}, {"tests/test_a.py": "def broken(:\n"}), set())

    def test_non_test_files_are_ignored(self):
        self.assertEqual(
            self.codes(
                {"openfooty_agents/mod.py": "x = 1\n"},
                {"openfooty_agents/mod.py": "y = 2\n"},
            ),
            set(),
        )

    def test_summary_is_fixed_text(self):
        violations = (Violation("tests/test_a.py", TEST_METHOD_REMOVED), Violation("tests/test_b.py", TEST_SKIPPED))
        self.assertEqual(
            summarize(violations), "Patch weakens test coverage (test_method_removed, test_skipped)")
        self.assertNotIn("tests/", summarize(violations))


if __name__ == "__main__":
    unittest.main()
