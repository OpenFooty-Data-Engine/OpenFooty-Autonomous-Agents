import unittest
from dataclasses import replace

from openfooty_agents.coordinator.completion import (
    CheckEvidence, CompletionEvidence, IndependentReview,
    completion_evidence_errors, is_completion_ready,
)


def valid_evidence():
    head = "b" * 40
    tree = "c" * 40
    return CompletionEvidence(
        repository="OpenFooty-Data-Engine/football-prediction-app",
        pull_request=42, pr_state="open", is_draft=False, merged=False,
        author_id="engineering-agent",
        pr_head_sha=head,
        tested_base_sha="a" * 40,
        tested_tree_sha=tree,
        published_tree_sha=tree,
        required_checks=("unit-tests", "handoff-action-smoke"),
        check_runs=(
            CheckEvidence("unit-tests", head, "completed", "success"),
            CheckEvidence("handoff-action-smoke", head, "completed", "success"),
        ),
        independent_review=IndependentReview(
            "auditor-agent", "auditor", head, "approved",
        ),
    )


class CompletionEvidenceTests(unittest.TestCase):
    def test_exact_head_checks_tree_and_independent_review_are_required(self):
        self.assertTrue(is_completion_ready(valid_evidence()))
        self.assertEqual(completion_evidence_errors(valid_evidence()), ())

    def test_missing_or_failed_required_check_blocks(self):
        evidence = valid_evidence()
        evidence = replace(evidence, check_runs=evidence.check_runs[:1])
        self.assertFalse(is_completion_ready(evidence))
        self.assertTrue(any("missing" in error for error in completion_evidence_errors(evidence)))

        failed = replace(
            valid_evidence(),
            check_runs=(CheckEvidence("unit-tests", "d" * 40, "completed", "failure"),
                        valid_evidence().check_runs[1]),
        )
        self.assertFalse(is_completion_ready(failed))

    def test_stale_review_or_non_independent_reviewer_blocks(self):
        evidence = valid_evidence()
        stale_review = replace(
            evidence, independent_review=replace(
                evidence.independent_review, reviewed_sha="d" * 40,
            ),
        )
        self.assertFalse(is_completion_ready(stale_review))
        self_review = replace(
            evidence, independent_review=replace(
                evidence.independent_review, reviewer_id=evidence.author_id,
            ),
        )
        self.assertFalse(is_completion_ready(self_review))

    def test_draft_pr_or_mismatched_tree_blocks(self):
        self.assertFalse(is_completion_ready(replace(valid_evidence(), is_draft=True)))
        self.assertFalse(is_completion_ready(replace(valid_evidence(), published_tree_sha="d" * 40)))

    def test_owner_signoff_requirement_is_respected(self):
        evidence = replace(valid_evidence(), owner_signoff_required=True)
        self.assertFalse(is_completion_ready(evidence))
        self.assertTrue(is_completion_ready(replace(evidence, owner_signed_off=True)))

    def test_closed_merged_pr_is_accepted_when_exact_evidence_is_valid(self):
        evidence = replace(valid_evidence(), pr_state="closed", merged=True)
        self.assertTrue(is_completion_ready(evidence))
        self.assertEqual(completion_evidence_errors(evidence), ())

    def test_closed_unmerged_and_open_merged_states_are_rejected(self):
        closed_unmerged = replace(valid_evidence(), pr_state="closed", merged=False)
        open_merged = replace(valid_evidence(), pr_state="open", merged=True)
        self.assertFalse(is_completion_ready(closed_unmerged))
        self.assertFalse(is_completion_ready(open_merged))

    def test_closed_merged_pr_is_accepted_when_exact_evidence_is_valid(self):
        evidence = replace(valid_evidence(), pr_state="closed", merged=True)
        self.assertTrue(is_completion_ready(evidence))
        self.assertEqual(completion_evidence_errors(evidence), ())

    def test_closed_unmerged_and_open_merged_states_are_rejected(self):
        closed_unmerged = replace(valid_evidence(), pr_state="closed", merged=False)
        open_merged = replace(valid_evidence(), pr_state="open", merged=True)
        self.assertFalse(is_completion_ready(closed_unmerged))
        self.assertFalse(is_completion_ready(open_merged))

    def test_no_evidence_fails_closed(self):
        self.assertFalse(is_completion_ready(None))
        self.assertTrue(completion_evidence_errors(None))


if __name__ == "__main__":
    unittest.main()
