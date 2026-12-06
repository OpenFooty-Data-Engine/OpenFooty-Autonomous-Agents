"""Fail-closed role and immutable-handoff contracts for the staged agent system.

This module defines policy primitives only. It does not create credentials,
workflows, queues, or claim that any role is deployed.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
from typing import Iterable


class Role(str, Enum):
    ENGINEERING = "engineering"
    AUDITOR = "auditor"
    EVIDENCE_REVIEW = "evidence_review"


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


ROLE_ACTIONS = {
    Role.ENGINEERING: frozenset({
        Action.READ_REPOSITORY, Action.READ_WORKFLOW_LOGS,
        Action.PROPOSE_PATCH, Action.PUBLISH_PR, Action.MERGE_ELIGIBLE_PR,
    }),
    Role.AUDITOR: frozenset({
        Action.READ_REPOSITORY, Action.READ_WORKFLOW_LOGS,
        Action.WRITE_REVIEW_REPORT, Action.APPROVE_PR,
    }),
    Role.EVIDENCE_REVIEW: frozenset({
        Action.READ_REPOSITORY, Action.READ_WORKFLOW_LOGS,
        Action.PREPARE_DECISION_PACKET,
    }),
}

ALLOWED_REPOSITORIES = frozenset({
    "OpenFooty-Data-Engine/football-prediction-app",
    "OpenFooty-Data-Engine/OpenFooty-Data-Engine",
})
_SHA = re.compile(r"^[0-9a-f]{40}$")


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
        if repository not in ALLOWED_REPOSITORIES:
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
