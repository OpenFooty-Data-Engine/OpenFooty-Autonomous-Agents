import json
import unittest
from dataclasses import replace

from openfooty_agents.coordinator.merge_gate import (
    MergeCheck, MergeEvidence, MergePolicy, MergeReview, MergeThread,
    evaluate_merge, serialize_merge_audit,
)

HEAD, BASE, TREE = "d"*40, "b"*40, "c"*40

def policy(**changes):
    value = MergePolicy(
        version="merge-policy-v1", enabled=True, dry_run=True,
        allowed_repositories=("OpenFooty-Data-Engine/football-prediction-app",),
        allowed_base_branches=("main",), required_checks=("unit-tests",),
        auditor_logins=("trusted-auditor",), owner_logins=("repo-owner",),
        high_risk_paths=("scripts/production.py",),
    )
    return replace(value, **changes)

def evidence(**changes):
    value = MergeEvidence(
        repository="OpenFooty-Data-Engine/football-prediction-app",
        pull_request=7, state="open", is_draft=False, merged=False,
        base_branch="main", author_login="engineer", task_executor_login="executor",
        head_sha=HEAD, base_sha=BASE, tested_base_sha=BASE,
        tested_tree_sha=TREE, published_tree_sha=TREE,
        checkpoint_repository="OpenFooty-Data-Engine/football-prediction-app",
        checkpoint_pull_request=7, checkpoint_base_sha=BASE,
        checkpoint_tree_sha=TREE, checkpoint_required_checks=("unit-tests",),
        checkpoint_auditor_logins=("trusted-auditor",),
        checkpoint_owner_signoff_required=False, checkpoint_owner_logins=(),
        changed_paths=("src/feature.py",),
        checks=(MergeCheck("unit-tests", HEAD, "completed", "success"),),
        reviews=(MergeReview("trusted-auditor", "APPROVED", HEAD, "2026-12-09T10:00:00Z"),),
        threads=(MergeThread("thread-1", True),),
        live_base_sha=BASE,
    )
    return replace(value, **changes)

class SafeMergeGateTests(unittest.TestCase):
    def test_routine_exact_head_passes_but_never_merges_in_dry_run(self):
        decision = evaluate_merge(evidence(), policy())
        self.assertTrue(decision.eligible)
        self.assertTrue(decision.dry_run)
        self.assertFalse(decision.should_merge)

    def test_organization_wildcard_allowlists_new_repositories(self):
        org_policy = policy(allowed_repositories=("OpenFooty-Data-Engine/*",))
        org_evidence = evidence(
            repository="OpenFooty-Data-Engine/new-repository",
            checkpoint_repository="OpenFooty-Data-Engine/new-repository",
        )
        self.assertTrue(evaluate_merge(org_evidence, org_policy).eligible)

        external = evidence(
            repository="external/new-repository",
            checkpoint_repository="external/new-repository",
        )
        self.assertFalse(evaluate_merge(external, org_policy).eligible)

    def test_missing_task_executor_or_external_checkpoint_is_rejected(self):
        self.assertFalse(evaluate_merge(evidence(task_executor_login=""), policy()).eligible)
        self.assertFalse(evaluate_merge(evidence(checkpoint_repository=""), policy()).eligible)
        self.assertFalse(evaluate_merge(evidence(checkpoint_base_sha=""), policy()).eligible)
        self.assertTrue(evaluate_merge(evidence(checkpoint_auditor_logins=("jacksonader003-ship-it",)), policy()).eligible)

    def test_missing_live_base_fails_closed(self):
        decision = evaluate_merge(evidence(live_base_sha=""), policy())
        self.assertFalse(decision.eligible)
        self.assertIn("PR base SHA does not match live base branch head", decision.reasons)

    def test_stale_pr_base_is_rejected_even_when_checkpoint_and_tests_match_that_old_base(self):
        stale = evidence(live_base_sha="a" * 40)
        decision = evaluate_merge(stale, policy())
        self.assertFalse(decision.eligible)
        self.assertIn("PR base SHA does not match live base branch head", decision.reasons)

    def test_repository_and_base_branch_are_allowlisted(self):
        self.assertFalse(evaluate_merge(evidence(repository="attacker/repo"), policy()).eligible)
        self.assertFalse(evaluate_merge(evidence(base_branch="release"), policy()).eligible)

    def test_stale_approval_and_new_head_are_rejected(self):
        stale = evidence(reviews=(MergeReview("trusted-auditor","APPROVED","e"*40,"2026-12-09T10:00:00Z"),))
        self.assertFalse(evaluate_merge(stale, policy()).eligible)
        moved = evidence(checkpoint_tree_sha="e"*40)
        self.assertFalse(evaluate_merge(moved, policy()).eligible)

    def test_missing_skipped_pending_or_wrong_sha_check_is_rejected(self):
        for checks in ((), (MergeCheck("unit-tests", HEAD, "completed", "skipped"),),
                       (MergeCheck("unit-tests", HEAD, "in_progress", ""),),
                       # A completion timestamp and successful conclusion do not
                       # override a contradictory non-terminal GitHub status.
                       (MergeCheck("handoff-action-smoke", HEAD, "in_progress", "success",
                                   "2026-12-09T19:17:31Z"),),
                       (MergeCheck("unit-tests", "e"*40, "completed", "success"),)):
            self.assertFalse(evaluate_merge(evidence(checks=checks), policy()).eligible)

    def test_wrong_reviewer_self_review_and_executor_review_are_rejected(self):
        for login in ("outsider", "engineer", "executor"):
            ev = evidence(reviews=(MergeReview(login,"APPROVED",HEAD,"2026-12-09T10:00:00Z"),))
            self.assertFalse(evaluate_merge(ev, policy()).eligible)

    def test_unresolved_threads_and_changes_requested_block(self):
        self.assertFalse(evaluate_merge(evidence(threads=(MergeThread("t",False),)), policy()).eligible)
        reviews=(MergeReview("trusted-auditor","APPROVED",HEAD,"2026-12-09T09:00:00Z"),
                 MergeReview("trusted-auditor","CHANGES_REQUESTED",HEAD,"2026-12-09T10:01:00Z"))
        self.assertFalse(evaluate_merge(evidence(reviews=reviews), policy()).eligible)

    def test_any_latest_change_request_blocks_regardless_of_trust(self):
        reviews=(MergeReview("trusted-auditor","APPROVED",HEAD,"2026-12-09T10:00:00Z"),
                 MergeReview("outsider","CHANGES_REQUESTED",HEAD,"2026-12-09T10:01:00Z"))
        self.assertFalse(evaluate_merge(evidence(reviews=reviews), policy()).eligible)

    def test_malformed_review_evidence_fails_closed(self):
        reviews=(MergeReview("trusted-auditor","APPROVED",HEAD,""),)
        decision = evaluate_merge(evidence(reviews=reviews), policy())
        self.assertFalse(decision.eligible)
        self.assertIn("Review evidence is malformed", decision.reasons)

    def test_stale_change_request_on_an_old_head_does_not_block_the_new_head(self):
        reviews=(MergeReview("trusted-auditor","APPROVED",HEAD,"2026-12-09T10:00:00Z"),
                 MergeReview("second-auditor","CHANGES_REQUESTED","e"*40,"2026-12-09T10:01:00Z"))
        self.assertTrue(evaluate_merge(evidence(reviews=reviews), policy()).eligible)

    def test_high_risk_paths_auto_merge_without_owner_approval_after_full_checks(self):
        ev=evidence(
            changed_paths=("scripts/production.py",),
            checkpoint_owner_signoff_required=True,
            checkpoint_owner_logins=("repo-owner",),
        )
        decision=evaluate_merge(ev, policy(owner_logins=()))
        self.assertTrue(decision.eligible)
        self.assertEqual(decision.risk_tier, "high")
        self.assertEqual(decision.owner_login, "")

    def test_high_risk_requires_complete_exact_head_check_inventory(self):
        ev=evidence(changed_paths=("scripts/production.py",))
        self.assertFalse(evaluate_merge(replace(ev, check_inventory_complete=False), policy()).eligible)
        failed=(MergeCheck("unit-tests", HEAD, "completed", "success"),
                MergeCheck("security-scan", HEAD, "completed", "failure"))
        self.assertFalse(evaluate_merge(replace(ev, checks=failed), policy()).eligible)
        stale=(MergeCheck("unit-tests", HEAD, "completed", "success"),
               MergeCheck("security-scan", "e"*40, "completed", "success"))
        self.assertFalse(evaluate_merge(replace(ev, checks=stale), policy()).eligible)

    def test_high_risk_tolerates_only_a_queued_check_that_never_started(self):
        high_risk = evidence(
            changed_paths=("scripts/production.py",),
            checks=(
                MergeCheck("unit-tests", HEAD, "completed", "success"),
                MergeCheck("third-party-review", HEAD, "queued", ""),
            ),
        )
        self.assertFalse(evaluate_merge(high_risk, policy()).eligible)

        tolerated = replace(high_risk, queued_check_timeouts=("third-party-review",))
        decision = evaluate_merge(tolerated, policy())
        self.assertTrue(decision.eligible)
        self.assertEqual(decision.queued_check_timeouts, ("third-party-review",))

        # A check that reports a failure is judged on that failure, even when a
        # caller claims it timed out.
        failed = replace(
            high_risk,
            checks=(
                MergeCheck("unit-tests", HEAD, "completed", "success"),
                MergeCheck("third-party-review", HEAD, "completed", "failure"),
            ),
            queued_check_timeouts=("third-party-review",),
        )
        self.assertFalse(evaluate_merge(failed, policy()).eligible)

        # A required check is never tolerated.
        required_queued = replace(
            high_risk,
            checks=(MergeCheck("unit-tests", HEAD, "queued", ""),),
            queued_check_timeouts=("unit-tests",),
        )
        self.assertFalse(evaluate_merge(required_queued, policy()).eligible)

    def test_high_risk_allows_optional_skips_but_required_checks_must_pass(self):
        ev=evidence(
            changed_paths=("scripts/production.py",),
            checks=(
                MergeCheck("unit-tests", HEAD, "completed", "success"),
                MergeCheck("optional-integration", HEAD, "completed", "skipped"),
            ),
        )
        self.assertTrue(evaluate_merge(ev, policy()).eligible)
        required_skipped = replace(ev, checks=(
            MergeCheck("unit-tests", HEAD, "completed", "skipped"),
            MergeCheck("optional-integration", HEAD, "completed", "success"),
        ))
        self.assertFalse(evaluate_merge(required_skipped, policy()).eligible)

    def test_owner_opt_in_is_required_for_execution_and_dry_run_never_merges(self):
        dry = evaluate_merge(evidence(), policy(dry_run=True))
        self.assertTrue(dry.eligible)
        self.assertFalse(dry.should_merge)
        live = evaluate_merge(evidence(), policy(dry_run=False))
        self.assertTrue(live.eligible)
        self.assertTrue(live.should_merge)
        disabled = evaluate_merge(evidence(), policy(enabled=False, dry_run=False))
        self.assertFalse(disabled.eligible)
        self.assertFalse(disabled.should_merge)

    def test_policy_opt_out_and_checkpoint_policy_mismatch_block(self):
        self.assertFalse(evaluate_merge(evidence(),policy(enabled=False)).eligible)
        self.assertFalse(evaluate_merge(evidence(checkpoint_required_checks=("different-check",)),policy()).eligible)

    def test_audit_id_changes_when_any_evidence_changes(self):
        original = evaluate_merge(evidence(), policy())
        changed_check = evidence(checks=(MergeCheck("unit-tests", HEAD, "completed", "failure"),))
        changed_review = evidence(reviews=())
        changed_base = evidence(base_sha="a" * 40, tested_base_sha="a" * 40, live_base_sha="a" * 40)
        changed_live_base = evidence(live_base_sha="a" * 40)
        self.assertNotEqual(original.audit_id, evaluate_merge(changed_check, policy()).audit_id)
        self.assertNotEqual(original.audit_id, evaluate_merge(changed_review, policy()).audit_id)
        self.assertNotEqual(original.audit_id, evaluate_merge(changed_base, policy()).audit_id)
        self.assertNotEqual(original.audit_id, evaluate_merge(changed_live_base, policy()).audit_id)
        self.assertEqual(original.audit_id, original.evidence_fingerprint)

    def test_audit_is_machine_readable_and_contains_no_credentials(self):
        decision=evaluate_merge(evidence(),policy())
        payload=json.loads(serialize_merge_audit(decision,"2026-12-09T12:00:00Z"))
        self.assertEqual(payload["decision"]["audit_id"],decision.audit_id)
        self.assertFalse(payload["decision"]["should_merge"])
        self.assertEqual(payload["decision"]["tested_base_sha"], BASE)
        self.assertEqual(payload["decision"]["live_base_sha"], BASE)
        self.assertIn("unit-tests|" + HEAD + "|completed|success|", payload["decision"]["check_evidence"])
        self.assertTrue(any(item.startswith("trusted-auditor|APPROVED|" + HEAD) for item in payload["decision"]["review_evidence"]))
        self.assertNotIn("token",serialize_merge_audit(decision).lower())

if __name__ == "__main__":
    unittest.main()
