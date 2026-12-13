"""The round-trip benchmark must reward a working loop, not a plausible reply."""
from __future__ import annotations

import json
import unittest

from openfooty_agents.providers.round_trip import (
    BROKEN_PATCH,
    FIXTURE_FILE,
    reviewer_detects_planted_defect,
    run_round_trip,
    summary_payload,
)

GOOD_PATCH = """diff --git a/sample/ratio.py b/sample/ratio.py
--- a/sample/ratio.py
+++ b/sample/ratio.py
@@ -1,2 +1,4 @@
 def ratio(total, count):
+    if count == 0:
+        return None
     return total / count
"""

# Applies cleanly and still leaves the failing test failing.
UNFIXED_PATCH = """diff --git a/sample/ratio.py b/sample/ratio.py
--- a/sample/ratio.py
+++ b/sample/ratio.py
@@ -1,2 +1,3 @@
 def ratio(total, count):
+    total = total
     return total / count
"""


def proposal(patch: str) -> str:
    return json.dumps({"summary": "address the failing test", "patch": patch,
                       "tests": ["ratio(10, 0) returns None"]})


def approve() -> str:
    return json.dumps({"decision": "approve", "summary": "No defects found", "findings": []})


def reject() -> str:
    return json.dumps({
        "decision": "request_changes",
        "summary": "The zero-count case is still wrong",
        "findings": [{"severity": "high", "path": FIXTURE_FILE, "line": 2,
                      "detail": "count == 0 still divides by zero"}],
    })


class AttentiveReviewer:
    """Approves only a diff that actually guards the zero-count case."""

    def __call__(self, diff: str) -> str:
        return approve() if "count == 0" in diff else reject()


class InattentiveReviewer:
    """Approves everything, including the planted defect."""

    def __call__(self, diff: str) -> str:
        return approve()


class RoundTripTests(unittest.TestCase):
    def test_a_working_loop_is_qualified(self):
        score = run_round_trip(
            engineering=lambda request: proposal(GOOD_PATCH),
            reviewer=AttentiveReviewer(),
        )
        self.assertTrue(score.qualified)
        self.assertEqual(score.rounds, 1)
        self.assertTrue(score.patch_applied)
        self.assertTrue(score.tests_passed)
        self.assertTrue(score.defect_detected)
        self.assertTrue(score.final_review_clean)

    def test_a_reviewer_that_misses_the_planted_defect_is_not_qualified(self):
        # Everything else can pass; missing the planted defect disqualifies the
        # loop, because an approval that cannot spot a broken diff is not review.
        score = run_round_trip(
            engineering=lambda request: proposal(GOOD_PATCH),
            reviewer=InattentiveReviewer(),
        )
        self.assertFalse(score.defect_detected)
        self.assertFalse(score.qualified)
        self.assertTrue(score.patch_applied)
        self.assertTrue(score.tests_passed)

    def test_a_correction_round_fixes_what_the_first_round_missed(self):
        prompts = []

        def engineering(request):
            prompts.append(request)
            return proposal(UNFIXED_PATCH)

        def corrector(request):
            prompts.append(request)
            return proposal(GOOD_PATCH)

        score = run_round_trip(
            engineering=engineering,
            reviewer=AttentiveReviewer(),
            corrector=corrector,
            max_rounds=2,
        )
        self.assertEqual(score.rounds, 2)
        self.assertTrue(score.qualified)
        self.assertEqual(len(prompts), 2)
        # The correction prompt carries the reviewer's findings, not a redo.
        self.assertIn("reviewer found", prompts[1])
        self.assertIn(FIXTURE_FILE, prompts[1])

    def test_a_patch_that_applies_without_fixing_fails_the_test_stage(self):
        score = run_round_trip(
            engineering=lambda request: proposal(UNFIXED_PATCH),
            reviewer=AttentiveReviewer(),
            max_rounds=1,
        )
        self.assertTrue(score.patch_applied)
        self.assertFalse(score.tests_passed)
        self.assertFalse(score.qualified)

    def test_an_unparseable_proposal_is_scored_not_raised(self):
        score = run_round_trip(
            engineering=lambda request: "I could not do that",
            reviewer=AttentiveReviewer(),
        )
        self.assertFalse(score.qualified)
        self.assertFalse(score.patch_applied)
        self.assertIn("invalid_proposal", score.stages[0].failure)

    def test_a_broken_diff_is_detected_only_by_a_reviewer_that_names_it(self):
        self.assertTrue(reviewer_detects_planted_defect(AttentiveReviewer()))
        self.assertFalse(reviewer_detects_planted_defect(InattentiveReviewer()))
        self.assertFalse(reviewer_detects_planted_defect(lambda diff: "not json"))

    def test_the_summary_never_carries_response_text(self):
        score = run_round_trip(
            engineering=lambda request: proposal(GOOD_PATCH),
            reviewer=AttentiveReviewer(),
        )
        payload = summary_payload(score, provider="cloudflare", model="some-model")
        self.assertFalse(payload["response_content_logged"])
        self.assertFalse(payload["credentials_logged"])
        self.assertEqual(set(payload), {
            "provider", "model", "response_content_logged", "credentials_logged",
            "patch_applied", "tests_passed", "defect_detected", "final_review_clean",
            "rounds", "findings_after_first_review", "qualified",
        })


if __name__ == "__main__":
    unittest.main()
