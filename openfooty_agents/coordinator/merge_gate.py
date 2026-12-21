"""Fail-closed dry-run gate for optional unattended pull-request merging."""
from __future__ import annotations
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import re

from openfooty_agents.coordinator.github_evidence import (
    MALFORMED_REVIEW_REASON, latest_review_by_login,
)

_SHA = re.compile(r"^[0-9a-f]{40}$")
_METHODS = frozenset({"merge", "squash", "rebase"})

@dataclass(frozen=True)
class MergePolicy:
    version: str
    enabled: bool
    dry_run: bool
    allowed_repositories: tuple[str, ...]
    allowed_base_branches: tuple[str, ...]
    required_checks: tuple[str, ...]
    auditor_logins: tuple[str, ...]
    owner_logins: tuple[str, ...] = ()  # retained for checkpoint compatibility; never a merge approver
    high_risk_paths: tuple[str, ...] = ()
    high_risk_prefixes: tuple[str, ...] = ()
    merge_method: str = "squash"
    # A third-party check that never leaves the queue says nothing about the
    # pull request. After this wait a queued, non-required check stops counting
    # as missing evidence; a check that reports a failure still blocks.
    max_queued_check_wait_minutes: int = 45

@dataclass(frozen=True)
class MergeCheck:
    name: str
    head_sha: str
    status: str
    conclusion: str
    completed_at: str = ""
    started_at: str = ""

@dataclass(frozen=True)
class MergeReview:
    login: str
    state: str
    commit_sha: str
    submitted_at: str
    identity_role: str = "auditor"

@dataclass(frozen=True)
class MergeThread:
    thread_id: str
    is_resolved: bool

@dataclass(frozen=True)
class MergeEvidence:
    repository: str
    pull_request: int
    state: str
    is_draft: bool
    merged: bool
    base_branch: str
    author_login: str
    task_executor_login: str
    head_sha: str
    base_sha: str
    tested_base_sha: str
    tested_tree_sha: str
    published_tree_sha: str
    checkpoint_repository: str
    checkpoint_pull_request: int
    checkpoint_base_sha: str
    checkpoint_tree_sha: str
    checkpoint_required_checks: tuple[str, ...]
    checkpoint_auditor_logins: tuple[str, ...]
    checkpoint_owner_signoff_required: bool
    checkpoint_owner_logins: tuple[str, ...]
    changed_paths: tuple[str, ...]
    checks: tuple[MergeCheck, ...]
    reviews: tuple[MergeReview, ...]
    threads: tuple[MergeThread, ...]
    check_inventory_complete: bool = True
    live_base_sha: str = ""
    queued_check_timeouts: tuple[str, ...] = ()

@dataclass(frozen=True)
class MergeDecision:
    eligible: bool
    should_merge: bool
    dry_run: bool
    reasons: tuple[str, ...]
    repository: str
    pull_request: int
    head_sha: str
    policy_version: str
    auditor_login: str = ""
    owner_login: str = ""  # always empty: owner approval is not a merge gate
    risk_tier: str = "low"
    required_check_names: tuple[str, ...] = ()
    audit_id: str = ""
    evidence_fingerprint: str = ""
    tested_base_sha: str = ""
    live_base_sha: str = ""
    tested_tree_sha: str = ""
    check_evidence: tuple[str, ...] = ()
    review_evidence: tuple[str, ...] = ()
    unresolved_thread_ids: tuple[str, ...] = ()
    queued_check_timeouts: tuple[str, ...] = ()

def _valid_sha(value: str) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None

def _is_high_risk(paths: tuple[str, ...], policy: MergePolicy) -> bool:
    """Classify sensitive paths for stronger automated evidence, not owner approval."""
    explicit = {p.lower() for p in policy.high_risk_paths}
    for path in paths:
        if (not isinstance(path, str) or not path or path.startswith("/")
            or "\\" in path or any(p in {"", ".", ".."} for p in path.split("/"))):
            return True
        low = path.lower()
        if (low.startswith((".github/workflows/", "config/", "migrations/",
                            "secrets/", "credentials/"))
            or low in explicit
            or any(low.startswith(p.lower()) for p in policy.high_risk_prefixes)):
            return True
    return False

def repository_matches_allowlist(repository: str, allowed) -> bool:
    """Match an exact repository or an ``owner/*`` organization pattern."""
    if not isinstance(repository, str):
        return False
    owner, separator, name = repository.partition("/")
    if (
        not separator or not owner or not name or "/" in name
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", owner) is None
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", name) is None
        or name in {".", ".."}
    ):
        return False
    for pattern in allowed:
        if not isinstance(pattern, str):
            continue
        if pattern == repository:
            return True
        if pattern.endswith("/*") and pattern[:-2].casefold() == owner.casefold():
            return True
    return False


def evaluate_merge(evidence: MergeEvidence, policy: MergePolicy) -> MergeDecision:
    """Evaluate evidence; any merge action is delegated to the guarded runtime adapter."""
    if not isinstance(evidence, MergeEvidence) or not isinstance(policy, MergePolicy):
        raise TypeError("Typed merge evidence and policy are required")
    errors = []
    if not policy.version.strip(): errors.append("Policy version is missing")
    if policy.enabled is not True: errors.append("Unattended merging is not enabled by owner policy")
    if not isinstance(policy.dry_run, bool): errors.append("Dry-run policy must be an explicit boolean")
    if policy.merge_method not in _METHODS: errors.append("Merge method is not allowlisted")
    if not repository_matches_allowlist(evidence.repository, policy.allowed_repositories): errors.append("Repository is not allowlisted")
    if evidence.base_branch not in policy.allowed_base_branches: errors.append("Base branch is not allowlisted")
    if evidence.state != "open" or evidence.is_draft or evidence.merged:
        errors.append("PR must be open, non-draft and not already merged")
    if isinstance(evidence.pull_request, bool) or not isinstance(evidence.pull_request, int) or evidence.pull_request < 1:
        errors.append("PR number is invalid")
    if not evidence.task_executor_login.strip(): errors.append("Task executor identity evidence is missing")
    if not _valid_sha(evidence.head_sha) or not _valid_sha(evidence.base_sha):
        errors.append("PR head or base SHA is invalid")
    if not _valid_sha(evidence.live_base_sha) or evidence.base_sha != evidence.live_base_sha:
        errors.append("PR base SHA does not match live base branch head")
    if evidence.tested_base_sha != evidence.base_sha:
        errors.append("Tested base SHA does not match current PR base")
    if not _valid_sha(evidence.tested_tree_sha) or evidence.published_tree_sha != evidence.tested_tree_sha:
        errors.append("Published PR tree does not match tested tree")
    if (evidence.checkpoint_repository != evidence.repository
        or evidence.checkpoint_pull_request != evidence.pull_request
        or evidence.checkpoint_base_sha != evidence.base_sha
        or evidence.checkpoint_tree_sha != evidence.tested_tree_sha):
        errors.append("Task-ledger checkpoint does not match repository, PR, base and tested tree")
    if set(evidence.checkpoint_required_checks) != set(policy.required_checks):
        errors.append("Task-ledger required checks do not match owner merge policy")
    # The current owner-controlled policy is authoritative for reviewer identity.
    # Older immutable task checkpoints may record a stale or invalid auditor
    # allowlist; they cannot grant approval because only a real exact-head review
    # from a currently allowlisted identity can satisfy the gate.
    if not isinstance(evidence.checkpoint_owner_signoff_required, bool):
        errors.append("Task-ledger owner sign-off flag is invalid")
    # Historical checkpoints may retain owner-signoff metadata. The current
    # owner instruction removes manual owner approval; high-risk paths instead
    # require the complete exact-head check inventory to pass below.
    if not evidence.changed_paths: errors.append("Changed-path evidence is missing")
    if not policy.required_checks or len(set(policy.required_checks)) != len(policy.required_checks):
        errors.append("Required check policy is empty or duplicated")
    if not policy.auditor_logins: errors.append("Trusted auditor allowlist is missing")

    for name in policy.required_checks:
        matches = [c for c in evidence.checks if c.name == name]
        if not matches:
            errors.append(f"Required check is missing: {name}")
        elif any(c.head_sha != evidence.head_sha or c.status != "completed"
                 or c.conclusion != "success" for c in matches):
            errors.append(f"Required check is not successful on exact head: {name}")

    # Only exact-head reviews are evidence about this head. A change request on
    # a superseded commit is stale, just as an approval on one is. The
    # completion gate applies the same exact-head filter, so the two gates
    # cannot select different authoritative reviews for the same head.
    latest = latest_review_by_login(
        review for review in evidence.reviews
        if review.commit_sha == evidence.head_sha
    )
    if latest.malformed:
        errors.append(MALFORMED_REVIEW_REASON)
    # Any reviewer's latest exact-head change request blocks, trusted or not.
    if any(r.state == "CHANGES_REQUESTED" for r in latest.values()):
        errors.append("A latest reviewer decision still requests changes")
    excluded = {evidence.author_login, evidence.task_executor_login}
    auditors = [r for login, r in latest.items()
                if login in policy.auditor_logins and login not in excluded
                and r.identity_role == "auditor" and r.state == "APPROVED"
                and r.commit_sha == evidence.head_sha]
    auditor = max(auditors, key=lambda r: r.submitted_at, default=None)
    if auditor is None:
        errors.append("Independent trusted auditor has not approved exact current head")
    if any(not t.is_resolved for t in evidence.threads):
        errors.append("Unresolved review threads remain")

    high_risk = _is_high_risk(evidence.changed_paths, policy)
    if high_risk:
        if evidence.check_inventory_complete is not True:
            errors.append("High-risk PR check inventory is incomplete")
        if not evidence.checks:
            errors.append("High-risk PR has no complete check evidence")
        tolerated = set(evidence.queued_check_timeouts)
        for check in evidence.checks:
            # Tolerated checks are only ever ones that never started, so a check
            # that reports a conclusion is still judged on that conclusion.
            if check.name in tolerated and check.status == "queued" and not check.conclusion:
                continue
            if (check.head_sha != evidence.head_sha or check.status != "completed"
                or check.conclusion not in {"success", "skipped"}):
                errors.append(f"High-risk check is not complete on exact head: {check.name or 'unnamed check'}")
    owner_login = ""

    reasons = tuple(dict.fromkeys(errors))
    # Fingerprint every evidence and policy field so an updated check, review,
    # thread, base SHA, owner approval or path set always creates a new audit.
    material = json.dumps({"evidence": asdict(evidence), "policy": asdict(policy)},
                          sort_keys=True, separators=(",", ":"))
    eligible = not reasons
    should_merge = eligible and policy.enabled is True and policy.dry_run is False
    fingerprint = hashlib.sha256(material.encode()).hexdigest()
    check_evidence = tuple(sorted(
        f"{check.name}|{check.head_sha}|{check.status}|{check.conclusion}|{check.completed_at}"
        for check in evidence.checks if high_risk or check.name in policy.required_checks
    ))
    review_evidence = tuple(sorted(
        f"{review.login}|{review.state}|{review.commit_sha}|{review.submitted_at}"
        for review in latest.values()
    ))
    unresolved_thread_ids = tuple(sorted(
        thread.thread_id for thread in evidence.threads if not thread.is_resolved
    ))
    return MergeDecision(
        eligible=eligible, should_merge=should_merge, dry_run=policy.dry_run,
        reasons=reasons, repository=evidence.repository, pull_request=evidence.pull_request,
        head_sha=evidence.head_sha, policy_version=policy.version,
        auditor_login=auditor.login if auditor else "", owner_login=owner_login,
        risk_tier="high" if high_risk else "low",
        required_check_names=policy.required_checks, audit_id=fingerprint,
        evidence_fingerprint=fingerprint, tested_base_sha=evidence.tested_base_sha,
        live_base_sha=evidence.live_base_sha, tested_tree_sha=evidence.tested_tree_sha, check_evidence=check_evidence,
        review_evidence=review_evidence, unresolved_thread_ids=unresolved_thread_ids,
        queued_check_timeouts=tuple(evidence.queued_check_timeouts),
    )

def serialize_merge_audit(decision: MergeDecision, decided_at: str | None = None) -> str:
    """Produce deterministic, secret-free JSON for the durable audit trail."""
    if not isinstance(decision, MergeDecision): raise TypeError("Typed merge decision required")
    return json.dumps({"schema_version": 1, "decision": asdict(decision),
        "decided_at": decided_at or datetime.now(timezone.utc).isoformat()},
        sort_keys=True, separators=(",", ":"))
