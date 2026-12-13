"""Regression tests for shared role capabilities and SHA-bound handoffs."""
import unittest

from openfooty_agents.contracts.role_contract import (
    ALLOWED_ORGANIZATIONS, ALLOWED_REPOSITORIES, Action, HandoffManifest, Role,
    is_allowed_repository, is_review_only_repository, permits,
)


class RoleCapabilityTests(unittest.TestCase):
    def test_auditor_can_review_but_cannot_edit_or_merge(self):
        self.assertTrue(permits(Role.AUDITOR, Action.APPROVE_PR))
        for action in (Action.PROPOSE_PATCH, Action.PUBLISH_PR, Action.MERGE_PR,
                       Action.MERGE_ELIGIBLE_PR, Action.CHANGE_CONTROL_PLANE):
            self.assertFalse(permits(Role.AUDITOR, action))

    def test_engineering_and_evidence_review_cannot_approve(self):
        for role in (Role.ENGINEERING, Role.ENGINEERING2, Role.EVIDENCE_REVIEW):
            self.assertFalse(permits(role, Action.APPROVE_PR))
            self.assertFalse(permits(role, Action.MERGE_PR))
            self.assertFalse(permits(role, Action.MERGE_ELIGIBLE_PR))

    def test_handoff_is_bound_to_exact_sha_and_file_set(self):
        sha = "a" * 40
        files = ("README.md", "src/openfooty/example.py")
        manifest = HandoffManifest.create(
            "OpenFooty-Data-Engine/OpenFooty-Data-Engine", 12, sha, files)
        self.assertTrue(manifest.matches_snapshot(sha, files))
        self.assertFalse(manifest.matches_snapshot("b" * 40, files))
        self.assertFalse(manifest.matches_snapshot(sha, ("README.md",)))

    def test_invalid_repository_sha_pr_and_duplicate_files_are_rejected(self):
        valid_repo = "OpenFooty-Data-Engine/OpenFooty-Data-Engine"
        with self.assertRaises(ValueError):
            HandoffManifest.create("external/repo", 1, "a" * 40, ("README.md",))
        with self.assertRaises(ValueError):
            HandoffManifest.create(valid_repo, 0, "a" * 40, ("README.md",))
        with self.assertRaises(ValueError):
            HandoffManifest.create(valid_repo, 1, "bad-sha", ("README.md",))
        with self.assertRaises(ValueError):
            HandoffManifest.create(valid_repo, 1, "a" * 40, ("README.md", "README.md"))

    def test_all_organization_repositories_are_eligible(self):
        self.assertEqual(ALLOWED_ORGANIZATIONS, frozenset({"OpenFooty-Data-Engine"}))
        for repository in ALLOWED_REPOSITORIES:
            self.assertTrue(is_allowed_repository(repository))
        self.assertTrue(is_allowed_repository("OpenFooty-Data-Engine/OpenFooty-Agent-Actions"))
        self.assertTrue(is_allowed_repository("OpenFooty-Data-Engine/new-repository"))
        self.assertTrue(is_review_only_repository(
            "openfooty-data-engine/openfooty-autonomous-agents",
        ))
        self.assertFalse(is_review_only_repository(
            "OpenFooty-Data-Engine/OpenFooty-Agent-Actions",
        ))
        self.assertFalse(is_allowed_repository("external/OpenFooty-Data-Engine"))
        self.assertFalse(is_allowed_repository("OpenFooty-Data-Engine"))
        self.assertFalse(is_allowed_repository("OpenFooty-Data-Engine/"))
        self.assertFalse(is_allowed_repository("OpenFooty-Data-Engine/owner/repo"))
        self.assertFalse(is_allowed_repository("OpenFooty-Data-Engine/.."))
        self.assertFalse(is_allowed_repository("OpenFooty-Data-Engine/bad name"))
        self.assertFalse(is_allowed_repository(None))

    def test_handoff_accepts_a_new_organization_repository(self):
        manifest = HandoffManifest.create(
            "OpenFooty-Data-Engine/OpenFooty-Agent-Actions", 3, "a" * 40, ("README.md",),
        )
        self.assertEqual(manifest.repository, "OpenFooty-Data-Engine/OpenFooty-Agent-Actions")

    def test_all_seven_operational_seats_have_explicit_least_privilege_actions(self):
        self.assertTrue(permits(Role.COORDINATOR, Action.DISPATCH_TASK))
        self.assertFalse(permits(Role.COORDINATOR, Action.PUBLISH_PR))
        self.assertFalse(permits(Role.COORDINATOR, Action.APPROVE_PR))
        self.assertTrue(permits(Role.TESTING_RECOVERY, Action.PROPOSE_PATCH))
        self.assertTrue(permits(Role.ENGINEERING2, Action.PROPOSE_PATCH))
        self.assertFalse(permits(Role.ENGINEERING2, Action.APPROVE_PR))
        self.assertTrue(permits(Role.E2E_READINESS, Action.PREPARE_DECISION_PACKET))
        self.assertTrue(permits(Role.DATA_VALIDATION, Action.WRITE_VALIDATION_REPORT))
        self.assertTrue(permits(Role.RESEARCH_DOCS, Action.PROPOSE_PATCH))
        for role in (Role.COORDINATOR, Role.TESTING_RECOVERY, Role.E2E_READINESS,
                     Role.DATA_VALIDATION, Role.RESEARCH_DOCS):
            self.assertFalse(permits(role, Action.MERGE_PR))
            self.assertFalse(permits(role, Action.MERGE_ELIGIBLE_PR))
            self.assertFalse(permits(role, Action.CHANGE_CONTROL_PLANE))

    def test_data_completion_can_investigate_but_cannot_write_code_or_merge(self):
        self.assertTrue(permits(Role.DATA_COMPLETION, Action.READ_REPOSITORY))
        self.assertTrue(permits(Role.DATA_COMPLETION, Action.READ_WORKFLOW_LOGS))
        self.assertTrue(permits(Role.DATA_COMPLETION, Action.WRITE_VALIDATION_REPORT))
        self.assertTrue(permits(Role.DATA_COMPLETION, Action.PREPARE_DECISION_PACKET))
        for action in (Action.PROPOSE_PATCH, Action.PUBLISH_PR, Action.APPROVE_PR,
                       Action.MERGE_PR, Action.MERGE_ELIGIBLE_PR, Action.CHANGE_CONTROL_PLANE):
            self.assertFalse(permits(Role.DATA_COMPLETION, action))

    def test_unknown_role_or_action_fails_closed(self):
        self.assertFalse(permits("unknown", Action.READ_REPOSITORY))
        self.assertFalse(permits(Role.ENGINEERING, "unknown"))


if __name__ == "__main__":
    unittest.main()
