"""Exact-PR evidence gate required before a dispatcher may settle success."""
from __future__ import annotations

from dataclasses import dataclass

from openfooty_agents.contracts.role_contract import is_allowed_repository
from openfooty_agents.coordinator.github_evidence import MALFORMED_REVIEW_REASON


class StaleReviewCheckpointError(RuntimeError):
    """PR commit is not based on the exact commit recorded in its review checkpoint."""

_SHA = set("0123456789abcdef")


def _valid_sha(value: str) -> bool:
    return isinstance(value, str) and len(value) == 40 and set(value) <= _SHA


@dataclass(frozen=True)
class CheckEvidence:
    name: str
    head_sha: str
    status: str
    conclusion: str


@dataclass(frozen=True)
class IndependentReview:
    reviewer_id: str
    reviewer_role: str
    reviewed_sha: str
    decision: str


@dataclass(frozen=True)
class ReviewFinding:
    """One actionable inline finding tied to its exact reviewed commit."""
    finding_id: str
    reviewer_id: str
    reviewed_sha: str
    path: str
    body: str


@dataclass(frozen=True)
class CompletionEvidence:
    repository: str
    pull_request: int
    pr_state: str
    is_draft: bool
    merged: bool
    author_id: str
    pr_head_sha: str
    tested_base_sha: str
    tested_tree_sha: str
    published_tree_sha: str
    required_checks: tuple[str, ...]
    check_runs: tuple[CheckEvidence, ...]
    independent_review: IndependentReview
    owner_signoff_required: bool = False
    owner_signed_off: bool = False
    review_decision: str = ""
    review_reviewer_id: str = ""
    review_reviewed_sha: str = ""
    review_findings: tuple[ReviewFinding, ...] = ()
    pr_head_branch: str = ""
    pr_head_repository: str = ""
    review_error: str = ""


def completion_evidence_errors(evidence: CompletionEvidence | None) -> tuple[str, ...]:
    """Return safe reasons that prevent completion; never infer missing evidence."""
    if not isinstance(evidence, CompletionEvidence):
        return ("A verified PR completion evidence packet is required",)
    errors = []
    if not is_allowed_repository(evidence.repository):
        errors.append("Repository is outside the approved project scope")
    if isinstance(evidence.pull_request, bool) or not isinstance(evidence.pull_request, int) or evidence.pull_request < 1:
        errors.append("Pull request number is invalid")
    valid_lifecycle = (
        (evidence.pr_state == "open" and not evidence.merged)
        or (evidence.pr_state == "closed" and evidence.merged)
    )
    if not valid_lifecycle or evidence.is_draft:
        errors.append(
            "Pull request must be open and unmerged or closed and merged; "
            "draft and closed-unmerged PRs are not eligible"
        )
    if not _valid_sha(evidence.pr_head_sha):
        errors.append("Pull request head SHA is invalid")
    if not _valid_sha(evidence.tested_base_sha):
        errors.append("Tested base SHA is invalid")
    if not _valid_sha(evidence.tested_tree_sha) or evidence.tested_tree_sha != evidence.published_tree_sha:
        errors.append("Published Git tree does not match the tested tree")
    if not isinstance(evidence.author_id, str) or not evidence.author_id.strip():
        errors.append("Pull request author identity is missing")
    if not evidence.required_checks or len(set(evidence.required_checks)) != len(evidence.required_checks):
        errors.append("Required check names must be non-empty and unique")
    elif any(not isinstance(name, str) or not name.strip() for name in evidence.required_checks):
        errors.append("Required check names must be non-empty and unique")
    for required in evidence.required_checks:
        matching = [run for run in evidence.check_runs if run.name == required]
        if not matching:
            errors.append(f"Required check is missing: {required}")
            continue
        if any(
            run.head_sha != evidence.pr_head_sha
            or run.status != "completed"
            or run.conclusion != "success"
            for run in matching
        ):
            errors.append(f"Required check is not successful on the exact PR head: {required}")
    if evidence.review_error:
        errors.append(evidence.review_error)
    elif evidence.review_decision == "malformed":
        errors.append(MALFORMED_REVIEW_REASON)
    else:
        review = evidence.independent_review
        if not isinstance(review, IndependentReview):
            errors.append("Independent auditor review is missing")
        else:
            if not review.reviewer_id.strip() or review.reviewer_id == evidence.author_id:
                errors.append("Reviewer must be identified and independent from the PR author")
            if review.reviewer_role != "auditor" or review.decision != "approved":
                errors.append("An independent auditor approval is required")
            if review.reviewed_sha != evidence.pr_head_sha:
                errors.append("Auditor review does not match the exact PR head SHA")
    if evidence.owner_signoff_required and not evidence.owner_signed_off:
        errors.append("Owner sign-off is required before task completion")
    return tuple(errors)


def is_completion_ready(evidence: CompletionEvidence | None) -> bool:
    """Return True only when every exact-SHA completion requirement is met."""
    return not completion_evidence_errors(evidence)
