"""Fail-closed role and immutable-handoff contracts for the staged agent system.

This module defines policy primitives only. It does not create credentials,
workflows, queues, or claim that any role is deployed.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
from typing import Iterable

from openfooty_agents.policies.repository_registry import (
    ACCESS_DENIED,
    ACCESS_REVIEW_ONLY,
    access_for,
    is_valid_repository_name,
)


class Role(str, Enum):
    COORDINATOR = "coordinator"
    ENGINEERING = "engineering"
    ENGINEERING2 = "engineering2"
    EVIDENCE_REVIEW = "evidence_review"
    AUDITOR = "auditor"
    TESTING_RECOVERY = "testing_recovery"
    E2E_READINESS = "e2e_readiness"
    DATA_VALIDATION = "data_validation"
    RESEARCH_DOCS = "research_docs"
    DATA_COMPLETION = "data_completion"


TASK_ROLES = frozenset(role for role in Role if role is not Role.AUDITOR)


class Action(str, Enum):
    READ_REPOSITORY = "read_repository"
    READ_WORKFLOW_LOGS = "read_workflow_logs"
    PROPOSE_PATCH = "propose_patch"
    PUBLISH_PR = "publish_pr"
    WRITE_REVIEW_REPORT = "write_review_report"
    PREPARE_DECISION_PACKET = "prepare_decision_packet"
    APPROVE_PR = "approve_pr"
    MERGE_PR = "merge_pr"
    MERGE_ELIGIBLE_PR = "merge_eligible_pr"
    CHANGE_CONTROL_PLANE = "change_control_plane"
    DISPATCH_TASK = "dispatch_task"
    WRITE_VALIDATION_REPORT = "write_validation_report"


ROLE_ACTIONS = {
    Role.COORDINATOR: frozenset({
        Action.READ_REPOSITORY, Action.READ_WORKFLOW_LOGS,
        Action.PREPARE_DECISION_PACKET, Action.DISPATCH_TASK,
    }),
    Role.ENGINEERING: frozenset({
        Action.READ_REPOSITORY, Action.READ_WORKFLOW_LOGS,
        Action.PROPOSE_PATCH, Action.PUBLISH_PR,
    }),
    Role.ENGINEERING2: frozenset({
        Action.READ_REPOSITORY, Action.READ_WORKFLOW_LOGS,
        Action.PROPOSE_PATCH, Action.PUBLISH_PR,
    }),
    Role.EVIDENCE_REVIEW: frozenset({
        Action.READ_REPOSITORY, Action.READ_WORKFLOW_LOGS,
        Action.PREPARE_DECISION_PACKET,
    }),
    Role.AUDITOR: frozenset({
        Action.READ_REPOSITORY, Action.READ_WORKFLOW_LOGS,
        Action.WRITE_REVIEW_REPORT, Action.APPROVE_PR,
    }),
    Role.TESTING_RECOVERY: frozenset({
        Action.READ_REPOSITORY, Action.READ_WORKFLOW_LOGS,
        Action.PROPOSE_PATCH, Action.WRITE_REVIEW_REPORT,
    }),
    Role.E2E_READINESS: frozenset({
        Action.READ_REPOSITORY, Action.READ_WORKFLOW_LOGS,
        Action.WRITE_REVIEW_REPORT, Action.PREPARE_DECISION_PACKET,
    }),
    Role.DATA_VALIDATION: frozenset({
        Action.READ_REPOSITORY, Action.READ_WORKFLOW_LOGS,
        Action.PROPOSE_PATCH, Action.WRITE_VALIDATION_REPORT,
    }),
    Role.RESEARCH_DOCS: frozenset({
        Action.READ_REPOSITORY, Action.READ_WORKFLOW_LOGS,
        Action.PROPOSE_PATCH, Action.WRITE_REVIEW_REPORT,
    }),
    # Investigation seat: it may read evidence and prepare a decision packet, but
    # it can never propose/publish/approve/merge a patch or change the control plane.
    Role.DATA_COMPLETION: frozenset({
        Action.READ_REPOSITORY, Action.READ_WORKFLOW_LOGS,
        Action.WRITE_VALIDATION_REPORT, Action.PREPARE_DECISION_PACKET,
    }),
}

ALLOWED_REPOSITORIES = frozenset({
    "OpenFooty-Data-Engine/football-prediction-app",
    "OpenFooty-Data-Engine/OpenFooty-Data-Engine",
    "OpenFooty-Data-Engine/OpenFooty-Agent-Actions",
    "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox",
    # Review-only intake scope; no executor access profile is defined for this repo.
    "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents",
})

# Every repository in this organization is eligible for autonomous work.
# Execution still requires an owner-reviewed runtime policy block with trusted
# tests and an explicit path allowlist; this set only removes the code-level
# per-repository gate.
ALLOWED_ORGANIZATIONS = frozenset({"OpenFooty-Data-Engine"})

# Repositories in this set may be inspected for exact-head review evidence only.
# They must never receive a runtime execution profile or enter repair dispatch.
REVIEW_ONLY_REPOSITORIES = frozenset({
    "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents",
})
_SHA = re.compile(r"^[0-9a-f]{40}$")


def is_allowed_repository(repository: str) -> bool:
    """Return whether a repository is in the approved project scope.

    The registry in ``config/repositories.json`` is the authority; the module-level
    frozensets above are its seed and a test keeps the two in step. An unreadable
    registry denies everything rather than falling back to the seed, so a broken
    configuration cannot silently re-grant a repository somebody revoked.
    """
    if not is_valid_repository_name(repository):
        return False
    return access_for(repository) != ACCESS_DENIED


def is_review_only_repository(repository: str) -> bool:
    """Return whether a repository is restricted to exact-head review evidence."""
    if not is_valid_repository_name(repository):
        return False
    return access_for(repository) == ACCESS_REVIEW_ONLY


def permits(role: Role | str, action: Action | str) -> bool:
    """Return False for unknown roles/actions; never infer owner authority."""
    try:
        normalized_role = Role(role)
        normalized_action = Action(action)
    except (TypeError, ValueError):
        return False
    return normalized_action in ROLE_ACTIONS[normalized_role]


@dataclass(frozen=True)
class HandoffManifest:
    """Immutable identity for a downstream review of one exact source snapshot."""

    repository: str
    pull_request: int
    head_sha: str
    changed_files: tuple[str, ...]

    @classmethod
    def create(
        cls, repository: str, pull_request: int, head_sha: str,
        changed_files: Iterable[str],
    ) -> "HandoffManifest":
        files = tuple(changed_files)
        if not is_allowed_repository(repository):
            raise ValueError("Repository is outside the approved project scope")
        if isinstance(pull_request, bool) or not isinstance(pull_request, int) or pull_request < 1:
            raise ValueError("Pull request number must be a positive integer")
        if not isinstance(head_sha, str) or not _SHA.fullmatch(head_sha):
            raise ValueError("A full lowercase 40-character commit SHA is required")
        if not files or any(not isinstance(path, str) or not path.strip() for path in files):
            raise ValueError("Changed-file manifest must contain non-empty paths")
        if len(files) != len(set(files)):
            raise ValueError("Changed-file manifest contains duplicates")
        return cls(repository, pull_request, head_sha, files)

    def matches_snapshot(self, head_sha: str, changed_files: Iterable[str]) -> bool:
        """Reject stale or altered snapshots before any downstream review."""
        return (
            isinstance(head_sha, str)
            and _SHA.fullmatch(head_sha) is not None
            and head_sha == self.head_sha
            and tuple(changed_files) == self.changed_files
        )
