"""Durable checkpoint and exact-head auditor-feedback repair reconciliation."""
from __future__ import annotations
from dataclasses import dataclass, replace
import hashlib
import json
import re
from typing import Protocol

from openfooty_agents.contracts.role_contract import Role, is_allowed_repository, is_review_only_repository
from openfooty_agents.coordinator.completion import (
    StaleReviewCheckpointError, completion_evidence_errors,
)
from openfooty_agents.coordinator.failures import (
    BASE_MOVED, EVIDENCE_STALE, PULL_REQUEST_CLOSED,
)
from openfooty_agents.coordinator.ledger import LedgerSnapshot, mutate_snapshot
from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem, apply_failure, validate_task
from openfooty_agents.providers.routing import FailureKind
from openfooty_agents.policies.access_policy import (
    ACTIONS_PROFILE, APP_PROFILE, ENGINE_PROFILE, SANDBOX_PROFILE, MAX_TARGETS,
    RepositoryAccessProfile, safe_relative,
)

_SHA = re.compile(r"^[0-9a-f]{40}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_LOGIN = re.compile(r"^[A-Za-z0-9-]{1,39}$")
_PROFILES = {
    APP_PROFILE.repository: APP_PROFILE,
    ENGINE_PROFILE.repository: ENGINE_PROFILE,
    SANDBOX_PROFILE.repository: SANDBOX_PROFILE,
    ACTIONS_PROFILE.repository: ACTIONS_PROFILE,
}
_MAX_REPAIR_TASKS_PER_ORIGINAL = 3
# Examining one blocked review record costs a five-call evidence read whether or
# not it settles, so a pass examines a bounded slice. Settled records leave the
# blocked set, which makes the next pass take the next slice.
MAX_BLOCKED_REVIEWS_EXAMINED_PER_PASS = 5
REVIEW_ROLE = "evidence_review"
# A review-only repository has no execution lane, so an auditor changes-request
# is never a repair dispatch. The record stays queued instead; the same reason
# text is reused to recognise records a previous pass blocked by mistake.
REVIEW_ONLY_REPAIR_BLOCK_REASON = "Review-only repositories cannot enter repair dispatch"


@dataclass(frozen=True)
class ReviewCheckpoint:
    repository: str
    pull_request: int
    tested_base_sha: str
    tested_tree_sha: str
    required_checks: tuple[str, ...]
    auditor_logins: tuple[str, ...]
    owner_signoff_required: bool = False
    owner_logins: tuple[str, ...] = ()
    # Head the last full evidence read observed. Only used to skip a full read
    # while that head's required checks are provably still incomplete.
    observed_head_sha: str = ""
    # Fingerprint of the head, state, and check conclusions seen at that read.
    # An identical fingerprint proves the full read would return the same
    # verdict, so the five-call read is skipped instead of repeated.
    observed_digest: str = ""


@dataclass(frozen=True)
class ReviewReconcileResult:
    completed_task_ids: tuple[str, ...]
    pending_task_ids: tuple[str, ...]
    blocked_task_ids: tuple[str, ...]
    repair_task_ids: tuple[str, ...] = ()
    failed_task_ids: tuple[str, ...] = ()


class EvidenceReader(Protocol):
    def read(self, **kwargs): ...


def validate_review_checkpoint(checkpoint: ReviewCheckpoint) -> None:
    if not isinstance(checkpoint, ReviewCheckpoint):
        raise ValueError("A typed review checkpoint is required")
    if not is_allowed_repository(checkpoint.repository):
        raise ValueError("Review repository is outside the approved project scope")
    if isinstance(checkpoint.pull_request, bool) or not isinstance(checkpoint.pull_request, int) or checkpoint.pull_request < 1:
        raise ValueError("Review pull request number is invalid")
    if not _SHA.fullmatch(checkpoint.tested_base_sha or "") or not _SHA.fullmatch(checkpoint.tested_tree_sha or ""):
        raise ValueError("Review checkpoint requires full tested base and tree SHAs")
    for values, label in (
        (checkpoint.required_checks, "required checks"),
        (checkpoint.auditor_logins, "auditor logins"),
        (checkpoint.owner_logins, "owner logins"),
    ):
        if not isinstance(values, tuple) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f"Review checkpoint {label} must be non-empty strings")
        if len(values) != len(set(values)):
            raise ValueError(f"Review checkpoint {label} must be unique")
    if checkpoint.observed_digest and not _DIGEST.fullmatch(checkpoint.observed_digest):
        raise ValueError("Review checkpoint digest must be a hex fingerprint")
    if not checkpoint.required_checks or not checkpoint.auditor_logins:
        raise ValueError("Review checkpoint requires checks and at least one trusted auditor")
    if any(not _LOGIN.fullmatch(login) for login in checkpoint.auditor_logins + checkpoint.owner_logins):
        raise ValueError("Review checkpoint contains an invalid GitHub login")
    if not isinstance(checkpoint.owner_signoff_required, bool):
        raise ValueError("Owner sign-off setting must be boolean")
    if checkpoint.owner_signoff_required and not checkpoint.owner_logins:
        raise ValueError("Required owner sign-off needs at least one trusted owner login")
    if checkpoint.observed_head_sha and not _SHA.fullmatch(checkpoint.observed_head_sha):
        raise ValueError("Review checkpoint observed head must be a full Git object ID")


def encode_review_checkpoint(checkpoint: ReviewCheckpoint) -> str:
    validate_review_checkpoint(checkpoint)
    payload = {
        "version": 1, "repository": checkpoint.repository,
        "pull_request": checkpoint.pull_request,
        "tested_base_sha": checkpoint.tested_base_sha,
        "tested_tree_sha": checkpoint.tested_tree_sha,
        "required_checks": list(checkpoint.required_checks),
        "auditor_logins": list(checkpoint.auditor_logins),
        "owner_signoff_required": checkpoint.owner_signoff_required,
        "owner_logins": list(checkpoint.owner_logins),
    }
    if checkpoint.observed_head_sha:
        payload["observed_head_sha"] = checkpoint.observed_head_sha
    if checkpoint.observed_digest:
        payload["observed_digest"] = checkpoint.observed_digest
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if len(raw) > 1000:
        raise ValueError("Review checkpoint exceeds the ledger size limit")
    return raw


def decode_review_checkpoint(raw: str) -> ReviewCheckpoint:
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise ValueError
        checkpoint = ReviewCheckpoint(
            repository=payload["repository"], pull_request=payload["pull_request"],
            tested_base_sha=payload["tested_base_sha"], tested_tree_sha=payload["tested_tree_sha"],
            required_checks=tuple(payload["required_checks"]),
            auditor_logins=tuple(payload["auditor_logins"]),
            owner_signoff_required=payload.get("owner_signoff_required", False),
            owner_logins=tuple(payload.get("owner_logins", ())),
            observed_head_sha=payload.get("observed_head_sha", ""),
            observed_digest=payload.get("observed_digest", ""),
        )
        validate_review_checkpoint(checkpoint)
        if len(raw) > 1000:
            raise ValueError
        return checkpoint
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise ValueError("Stored review checkpoint is invalid") from None


def _checks_still_incomplete(evidence_reader, checkpoint: ReviewCheckpoint) -> bool:
    """True only when the recorded head provably cannot settle this cycle.

    Settlement needs every required check completed and successful on the head.
    While they are incomplete no review can settle the record, so the five-call
    full read would only confirm what one call already proves.
    """
    probe = getattr(evidence_reader, "checks_incomplete", None)
    if not callable(probe) or not checkpoint.observed_head_sha:
        return False
    try:
        return probe(
            repository=checkpoint.repository, pull_request=checkpoint.pull_request,
            head_sha=checkpoint.observed_head_sha,
            required_checks=checkpoint.required_checks,
        ) is True
    except Exception:  # noqa: BLE001 - a failed probe must fall back to the full read
        return False


def _settlement_unchanged(evidence_reader, checkpoint: ReviewCheckpoint) -> bool:
    """True only when a full read would provably return the same verdict.

    The fingerprint covers the head, the pull-request state, and every check
    conclusion, so a new review, a merge, or a rerun all change it. Any doubt
    (missing digest, unreadable probe) answers False and the full read runs.
    """
    if not checkpoint.observed_digest:
        return False
    probe = getattr(evidence_reader, "verdict_digest", None)
    if not callable(probe):
        return False
    try:
        digest = probe(
            repository=checkpoint.repository, pull_request=checkpoint.pull_request,
        )
    except Exception:  # noqa: BLE001 - an unreadable probe must fall back to the full read
        return False
    return isinstance(digest, str) and digest == checkpoint.observed_digest


def _verdict_digest_or_empty(evidence_reader, checkpoint: ReviewCheckpoint) -> str:
    probe = getattr(evidence_reader, "verdict_digest", None)
    if not callable(probe):
        return ""
    try:
        digest = probe(
            repository=checkpoint.repository, pull_request=checkpoint.pull_request,
        )
    except Exception:  # noqa: BLE001 - no fingerprint means the next cycle reads fully
        return ""
    return digest if isinstance(digest, str) else ""


def _record_observed_head(task, checkpoint: ReviewCheckpoint, evidence, digest: str = ""):
    head = getattr(evidence, "pr_head_sha", "")
    new_head = head if isinstance(head, str) and _SHA.fullmatch(head) else checkpoint.observed_head_sha
    if new_head == checkpoint.observed_head_sha and digest == checkpoint.observed_digest:
        return task
    return replace(
        task,
        checkpoint=encode_review_checkpoint(replace(
            checkpoint, observed_head_sha=new_head, observed_digest=digest,
        )),
    )


def _merge_state_or_none(evidence_reader, checkpoint: ReviewCheckpoint) -> str | None:
    """Read one lifecycle fact, never letting a read error change the decision."""
    reader = getattr(evidence_reader, "merge_state", None)
    if not callable(reader):
        return None
    try:
        return reader(repository=checkpoint.repository, pull_request=checkpoint.pull_request)
    except Exception:  # noqa: BLE001 - an unreadable state must not settle a record
        return None


def _settle_merged_checkpoint(task, checkpoint: ReviewCheckpoint, evidence):
    """Complete a review record whose pull request merged at a trusted head."""
    return replace(
        task, status=TaskStatus.COMPLETED, owner=None, last_error="",
        checkpoint=encode_review_checkpoint(
            replace(
                checkpoint,
                tested_tree_sha=getattr(
                    evidence, "published_tree_sha", checkpoint.tested_tree_sha,
                ),
            ),
        ),
    )


def _merged_head_is_trusted(evidence, checkpoint: ReviewCheckpoint) -> bool:
    """Prove a merged head carries the exact-head approval the gate would demand."""
    if getattr(evidence, "repository", None) != checkpoint.repository:
        return False
    if getattr(evidence, "pull_request", None) != checkpoint.pull_request:
        return False
    if getattr(evidence, "tested_base_sha", None) != checkpoint.tested_base_sha:
        return False
    if getattr(evidence, "is_draft", True):
        return False
    head = getattr(evidence, "pr_head_sha", None)
    if not isinstance(head, str) or not _SHA.fullmatch(head):
        return False
    required = getattr(evidence, "required_checks", None)
    if not isinstance(required, tuple) or set(required) != set(checkpoint.required_checks):
        return False
    runs = getattr(evidence, "check_runs", ()) or ()
    for name in checkpoint.required_checks:
        matching = [run for run in runs if getattr(run, "name", "") == name]
        if not matching:
            return False
        if any(
            getattr(run, "head_sha", "") != head
            or getattr(run, "status", "") != "completed"
            or getattr(run, "conclusion", "") != "success"
            for run in matching
        ):
            return False
    review = getattr(evidence, "independent_review", None)
    if getattr(review, "decision", "") != "approved":
        return False
    if getattr(review, "reviewed_sha", None) != head:
        return False
    if getattr(review, "reviewer_role", "") != "auditor":
        return False
    if getattr(review, "reviewer_id", None) not in checkpoint.auditor_logins:
        return False
    return True


def repair_is_moot(task: Task, tasks: dict[str, Task]) -> bool:
    """A repair whose lineage already completed has nothing left to repair."""
    seen = {task.task_id}
    parent = task.repair_of
    while parent is not None:
        if parent in seen or parent not in tasks:
            return False
        seen.add(parent)
        ancestor = tasks[parent]
        if ancestor.status is TaskStatus.COMPLETED:
            return True
        parent = ancestor.repair_of
    return False


def _evidence_matches_checkpoint(evidence, checkpoint: ReviewCheckpoint) -> bool:
    """Bind the returned packet to the exact checkpoint and trusted reviewer."""
    if getattr(evidence, "repository", None) != checkpoint.repository:
        return False
    if getattr(evidence, "pull_request", None) != checkpoint.pull_request:
        return False
    if getattr(evidence, "tested_base_sha", None) != checkpoint.tested_base_sha:
        return False
    if getattr(evidence, "tested_tree_sha", None) != checkpoint.tested_tree_sha:
        return False
    head = getattr(evidence, "pr_head_sha", None)
    if not isinstance(head, str) or not _SHA.fullmatch(head):
        return False
    pr_state = getattr(evidence, "pr_state", None)
    merged = getattr(evidence, "merged", True)
    valid_lifecycle = (
        (pr_state == "open" and merged is False)
        or (pr_state == "closed" and merged is True)
    )
    if (
        not valid_lifecycle
        or getattr(evidence, "is_draft", True)
        or getattr(evidence, "published_tree_sha", None) != checkpoint.tested_tree_sha
    ):
        return False
    required = getattr(evidence, "required_checks", None)
    if not isinstance(required, tuple) or set(required) != set(checkpoint.required_checks):
        return False
    review = getattr(evidence, "independent_review", None)
    if getattr(review, "reviewer_id", None) and getattr(review, "reviewer_id", None) not in checkpoint.auditor_logins:
        return False
    reviewer = getattr(evidence, "review_reviewer_id", "")
    reviewed_sha = getattr(evidence, "review_reviewed_sha", "")
    if reviewer and (reviewer not in checkpoint.auditor_logins or reviewed_sha != head):
        return False
    return True


def _root_task_id(task: Task, tasks: dict[str, Task]) -> str:
    current = task
    seen = set()
    while current.repair_of and current.repair_of in tasks and current.task_id not in seen:
        seen.add(current.task_id)
        current = tasks[current.repair_of]
    return current.task_id


def _build_repair_task(task: Task, checkpoint: ReviewCheckpoint, evidence, tasks: dict[str, Task]) -> Task:
    validate_task(task)
    if is_review_only_repository(task.repository):
        raise ValueError(REVIEW_ONLY_REPAIR_BLOCK_REASON)
    validate_review_checkpoint(checkpoint)
    if (
        not is_allowed_repository(task.repository)
        or checkpoint.repository != task.repository
        or getattr(evidence, "repository", None) != task.repository
        or getattr(evidence, "pr_head_repository", None) != task.repository
    ):
        raise ValueError("In-place repair evidence must identify the task's exact approved repository")
    reviewer = getattr(evidence, "review_reviewer_id", "")
    reviewed_sha = getattr(evidence, "review_reviewed_sha", "")
    findings = getattr(evidence, "review_findings", ())
    repair_branch = getattr(evidence, "pr_head_branch", "")
    if (
        getattr(evidence, "review_decision", "") != "changes_requested"
        or reviewer not in checkpoint.auditor_logins
        or reviewer == getattr(evidence, "author_id", None)
        or reviewed_sha != getattr(evidence, "pr_head_sha", None)
        or getattr(evidence, "tested_base_sha", None) != checkpoint.tested_base_sha
        or not isinstance(repair_branch, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,239}", repair_branch)
        or ".." in repair_branch or "//" in repair_branch
        or repair_branch.endswith(("/", "."))
        or not findings
        or len(findings) > 50
    ):
        raise ValueError("No trusted actionable exact-head auditor findings are available")
    if sum(len(getattr(item, "body", "")) for item in findings if isinstance(getattr(item, "body", ""), str)) > 12_000:
        raise ValueError("Auditor feedback exceeds the bounded repair instruction limit")
    profile = _PROFILES.get(task.repository)
    if profile is None:
        profile = RepositoryAccessProfile(
            key=task.repository, repository=task.repository,
            owner_signoff_paths=frozenset(), allowed_cloud_agent_paths=frozenset(),
        )

    grouped: dict[str, list[str]] = {}
    finding_ids = []
    for finding in findings:
        finding_id = getattr(finding, "finding_id", "")
        path = getattr(finding, "path", "")
        body = getattr(finding, "body", "")
        if (
            getattr(finding, "reviewer_id", None) != reviewer
            or getattr(finding, "reviewed_sha", None) != reviewed_sha
            or not isinstance(finding_id, str) or not finding_id.strip()
            or not isinstance(body, str) or not body.strip()
            or not isinstance(path, str) or not safe_relative(path, profile)
        ):
            raise ValueError("Auditor findings contain an invalid identity, SHA, path or instruction")
        finding_ids.append(finding_id)
        grouped.setdefault(path, []).append(
            f"Auditor finding {finding_id} (reviewed SHA {reviewed_sha}): {body[:1500]}"
        )
    if len(finding_ids) != len(set(finding_ids)):
        raise ValueError("Auditor finding identifiers must be unique")
    if len(grouped) > MAX_TARGETS:
        raise ValueError("Auditor findings exceed the bounded repair path limit")

    root_id = _root_task_id(task, tasks)
    equivalent = [
        item for item in tasks.values()
        if item.repair_pull_request == checkpoint.pull_request
        and item.repair_head_sha == reviewed_sha
        and item.status in (TaskStatus.QUEUED, TaskStatus.RUNNING)
    ]
    if equivalent:
        # The published engineering task and its evidence-review record both
        # carry the PR checkpoint. Returning the queued repair keeps one
        # in-place repair per reviewed head instead of a duplicate that goes
        # stale as soon as the first repair pushes.
        return equivalent[0]
    previous_repairs = [
        item for item in tasks.values()
        if item.repair_of and _root_task_id(item, tasks) == root_id
    ]
    if len(previous_repairs) >= _MAX_REPAIR_TASKS_PER_ORIGINAL:
        raise ValueError("Bounded auditor repair attempts are exhausted")

    identity = "|".join((
        task.task_id, str(checkpoint.pull_request), reviewed_sha,
        reviewer, ",".join(sorted(finding_ids)),
    ))
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    repair_id = f"repair-{digest}"
    work_items = tuple(
        WorkItem(
            item_id=f"finding-{hashlib.sha256(path.encode('utf-8')).hexdigest()[:12]}",
            title=f"Address auditor findings in {path}",
            paths=(path,),
            acceptance_criteria=tuple(grouped[path]),
        )
        for path in sorted(grouped)
    )
    criteria = tuple(task.acceptance_criteria) + (
        f"Repair of task {task.task_id}; original PR #{checkpoint.pull_request}.",
        f"All feedback is bound to reviewed PR head SHA {reviewed_sha}.",
        f"Trusted auditor: {reviewer}. Finding IDs: {', '.join(sorted(finding_ids))}.",
        "Address every listed finding, preserve the original task acceptance criteria, and rerun the trusted checks.",
    )
    repair = Task(
        task_id=repair_id,
        repository=task.repository,
        title=f"Repair PR #{checkpoint.pull_request} auditor feedback ({reviewed_sha[:12]})",
        priority=task.priority,
        work_items=work_items,
        acceptance_criteria=criteria,
        max_attempts=3,
        repair_of=task.task_id,
        role=Role.ENGINEERING2.value,
        repair_pull_request=checkpoint.pull_request,
        repair_branch=repair_branch,
        repair_head_sha=reviewed_sha,
        repair_pr_base_sha=checkpoint.tested_base_sha,
    )
    validate_task(repair)
    return repair


def _same_repair_definition(existing: Task, proposed: Task) -> bool:
    """Compare immutable repair instructions while allowing lifecycle progress."""
    return all(getattr(existing, field) == getattr(proposed, field) for field in (
        "task_id", "repository", "title", "priority", "work_items",
        "acceptance_criteria", "dependencies", "max_attempts", "repair_of", "role",
        "repair_pull_request", "repair_branch", "repair_head_sha", "repair_pr_base_sha",
    ))


# A block recorded because the pull request was in a particular state is only
# valid while that state holds. Once the pull request is merged or closed no
# later review can clear it, so the record must settle instead of waiting for
# an operator who was never told which fact changed.
_STALE_EVIDENCE_BLOCK_PREFIXES = (
    "PR commit parent does not match the tested review checkpoint",
    "Published PR tree does not match the tested review checkpoint",
)
_STATE_DEPENDENT_BLOCK_PREFIXES = (
    *_STALE_EVIDENCE_BLOCK_PREFIXES,
    "Merged pull request lacks valid exact-head completion evidence",
)


def is_stale_evidence_review_block(task: Task) -> bool:
    """Whether a block records evidence the pull request no longer carries.

    The checkpoint was taken from a head that has since been replaced, so
    nothing could satisfy it. That says nothing about the pull request itself:
    once intake rebuilds the same checkpoint from the live head, the recorded
    base and tree are live again and the record may return to the queue.
    """
    return (
        task.status is TaskStatus.BLOCKED
        and bool(task.checkpoint)
        and (task.last_error or "").startswith(_STALE_EVIDENCE_BLOCK_PREFIXES)
    )


def _reopenable_block(task: Task) -> bool:
    """Whether a blocked review record may be re-examined against its pull request."""
    return (
        task.status is TaskStatus.BLOCKED
        and bool(task.checkpoint)
        and (task.last_error or "").startswith(_STATE_DEPENDENT_BLOCK_PREFIXES)
    )


def is_self_resolving_review_block(task: Task) -> bool:
    """Whether a block clears itself once the pull request moves.

    A record blocked because the head was replaced, or because a repair was
    misrouted to a repository that cannot receive one, is not a verdict on the
    pull request and needs no operator. Every other block is a state the repair
    lane or a human must act on, so it stays visible.
    """
    return _reopenable_block(task) or is_misrouted_review_only_repair_block(task)


def is_misrouted_review_only_repair_block(task: Task) -> bool:
    """Whether a block records a repair dispatch this repository can never receive.

    Such a block is a control-plane routing error rather than a verdict on the
    pull request, so the same exact checkpoint may be returned to the review
    queue when intake sees the pull request again.
    """
    return (
        task.status is TaskStatus.BLOCKED
        and is_review_only_repository(task.repository)
        and (task.last_error or "").strip() == REVIEW_ONLY_REPAIR_BLOCK_REASON
    )


def _settle_blocked_review(task: Task, evidence_reader) -> Task | None:
    """Settle a blocked review record once its pull request is terminal.

    Returns the updated record, or None when the pull request is still open and
    a later review can still clear the block.
    """
    try:
        checkpoint = decode_review_checkpoint(task.checkpoint)
    except ValueError:
        return None
    state = _merge_state_or_none(evidence_reader, checkpoint)
    if state == "closed":
        return replace(
            apply_failure(
                task, FailureKind.INVALID_OUTPUT,
                "Published pull request was closed without merge "
                f"(PR #{checkpoint.pull_request})",
                failure_class=PULL_REQUEST_CLOSED,
            ),
            checkpoint="", owner=None,
        )
    if state != "merged":
        return None
    try:
        evidence = evidence_reader.read(
            repository=checkpoint.repository, pull_request=checkpoint.pull_request,
            tested_base_sha=checkpoint.tested_base_sha,
            tested_tree_sha=checkpoint.tested_tree_sha,
            required_checks=checkpoint.required_checks,
            auditor_logins=checkpoint.auditor_logins,
            owner_signoff_required=checkpoint.owner_signoff_required,
            owner_logins=checkpoint.owner_logins,
        )
    except StaleReviewCheckpointError:
        return replace(
            task, status=TaskStatus.FAILED, owner=None,
            last_error=(
                "Merged pull request does not descend from the tested base; "
                "completion could not be verified"
            ),
            failure_class=BASE_MOVED,
        )
    except Exception:
        return None
    if (
        _evidence_matches_checkpoint(evidence, checkpoint)
        and not completion_evidence_errors(evidence)
        and getattr(evidence, "review_decision", "") != "changes_requested"
    ):
        return replace(task, status=TaskStatus.COMPLETED, owner=None, last_error="")
    if (
        _merged_head_is_trusted(evidence, checkpoint)
        and getattr(evidence, "published_tree_sha", None) != checkpoint.tested_tree_sha
    ):
        return _settle_merged_checkpoint(task, checkpoint, evidence)
    # The pull request is merged and nothing can change afterwards, so asking
    # for reconciliation again would only repeat the same question.
    return replace(
        task, status=TaskStatus.FAILED, owner=None,
        last_error=(
            "Merged pull request lacks valid exact-head completion evidence; "
            "operator reconciliation required"
        ),
        failure_class=EVIDENCE_STALE,
    )


def _active_repair_descendants(task_id: str, tasks: dict[str, Task]) -> tuple[str, ...]:
    """Return active repair descendants so ancestor checkpoints stay dormant."""
    active_statuses = {
        TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.AWAITING_REVIEW,
    }
    active = []
    for candidate in tasks.values():
        if candidate.task_id == task_id or candidate.status not in active_statuses:
            continue
        current = candidate
        seen = set()
        while current.repair_of and current.repair_of in tasks and current.task_id not in seen:
            if current.repair_of == task_id:
                active.append(candidate.task_id)
                break
            seen.add(current.task_id)
            current = tasks[current.repair_of]
    return tuple(sorted(active))


def reconcile_review_once(
    store, evidence_reader: EvidenceReader, *, repositories: tuple[str, ...] | None = None,
) -> ReviewReconcileResult:
    """Complete approved tasks or enqueue idempotent repairs with CAS revalidation.

    An optional repository scope lets a sandbox-only workflow reconcile its own
    closed review PRs without mutating unrelated control-plane review tasks.
    """
    if repositories is not None and (
        not isinstance(repositories, tuple) or not repositories
        or len(repositories) != len(set(repositories))
        or any(not is_allowed_repository(repository) for repository in repositories)
    ):
        raise ValueError("Review repository scope must contain unique approved repositories")
    selected_repositories = None if repositories is None else frozenset(repositories)
    def reconcile(snapshot: LedgerSnapshot):
        tasks = {task.task_id: task for task in snapshot.tasks}
        completed, pending, blocked, repairs, failed = [], [], [], [], []
        changed = False
        for task in snapshot.tasks:
            if not _reopenable_block(task):
                continue
            if selected_repositories is not None and task.repository not in selected_repositories:
                continue
            settled = _settle_blocked_review(task, evidence_reader)
            if settled is None or settled == task:
                blocked.append(task.task_id)
                continue
            tasks[task.task_id] = settled
            {
                TaskStatus.COMPLETED: completed,
                TaskStatus.FAILED: failed,
            }.get(settled.status, pending).append(task.task_id)
            changed = True
        for task in snapshot.tasks:
            if task.status is not TaskStatus.AWAITING_REVIEW:
                continue
            active_repairs = _active_repair_descendants(task.task_id, tasks)
            if active_repairs:
                pending.append(task.task_id)
                repairs.extend(active_repairs)
                continue
            if selected_repositories is not None and task.repository not in selected_repositories:
                continue
            try:
                checkpoint = decode_review_checkpoint(task.checkpoint)
            except ValueError:
                tasks[task.task_id] = replace(
                    task, status=TaskStatus.BLOCKED, owner=None,
                    last_error="Review checkpoint is invalid; operator repair required",
                    failure_class=EVIDENCE_STALE,
                )
                blocked.append(task.task_id)
                changed = True
                continue
            if _checks_still_incomplete(evidence_reader, checkpoint):
                pending.append(task.task_id)
                continue
            # Nothing about this pull request has moved since the last full
            # read, so repeating the five-call read would only confirm it.
            if _settlement_unchanged(evidence_reader, checkpoint):
                pending.append(task.task_id)
                continue
            try:
                evidence = evidence_reader.read(
                    repository=checkpoint.repository, pull_request=checkpoint.pull_request,
                    tested_base_sha=checkpoint.tested_base_sha,
                    tested_tree_sha=checkpoint.tested_tree_sha,
                    required_checks=checkpoint.required_checks,
                    auditor_logins=checkpoint.auditor_logins,
                    owner_signoff_required=checkpoint.owner_signoff_required,
                    owner_logins=checkpoint.owner_logins,
                )
            except StaleReviewCheckpointError:
                # A checkpoint that can no longer be proven is terminal once the
                # pull request has merged: nothing in the repository is left to
                # fix, and no later cycle can restore the missing descent proof.
                # An open pull request is still actionable, so it stays blocked.
                state = _merge_state_or_none(evidence_reader, checkpoint)
                if state == "merged":
                    tasks[task.task_id] = replace(
                        task, status=TaskStatus.FAILED, owner=None,
                        last_error=(
                            "Merged pull request does not descend from the tested base; "
                            "completion could not be verified"
                        ),
                        failure_class=BASE_MOVED,
                    )
                    failed.append(task.task_id)
                else:
                    tasks[task.task_id] = replace(
                        task, status=TaskStatus.BLOCKED, owner=None,
                        last_error=(
                            "PR commit parent does not match the tested review checkpoint; "
                            "operator reconciliation required"
                        ),
                        failure_class=BASE_MOVED,
                    )
                    blocked.append(task.task_id)
                changed = True
                continue
            except Exception:
                pending.append(task.task_id)
                continue
            # A closed, unmerged PR cannot ever satisfy the review checkpoint.
            # Consume one bounded invalid-output attempt and clear the stale
            # checkpoint so the same task can be freshly scanned and retried.
            if getattr(evidence, "pr_state", "") == "closed" and not getattr(evidence, "merged", False):
                retried = apply_failure(
                    task, FailureKind.INVALID_OUTPUT,
                    "Published pull request was closed without merge",
                    failure_class=PULL_REQUEST_CLOSED,
                )
                tasks[task.task_id] = replace(retried, checkpoint="", owner=None)
                changed = True
                continue

            published_tree = getattr(evidence, "published_tree_sha", None)
            merged_pr = (
                getattr(evidence, "pr_state", "") == "closed"
                and getattr(evidence, "merged", False) is True
            )
            if published_tree != checkpoint.tested_tree_sha and merged_pr and _merged_head_is_trusted(evidence, checkpoint):
                # Repairs move the head after the checkpoint was recorded, so a
                # merged PR legitimately publishes a different tree. Re-anchor the
                # checkpoint on the approved merged head instead of blocking work
                # that is already finished.
                tasks[task.task_id] = _settle_merged_checkpoint(
                    task, checkpoint, evidence,
                )
                if task.task_id in repairs:
                    repairs.remove(task.task_id)
                completed.append(task.task_id)
                changed = True
                continue
            if published_tree != checkpoint.tested_tree_sha:
                tasks[task.task_id] = replace(
                    task, status=TaskStatus.BLOCKED, owner=None,
                    last_error=(
                        "Published PR tree does not match the tested review checkpoint; "
                        "operator reconciliation required"
                    ),
                    failure_class=EVIDENCE_STALE,
                )
                blocked.append(task.task_id)
                changed = True
                continue

            if not _evidence_matches_checkpoint(evidence, checkpoint):
                # A merged PR is terminal: missing or mismatched exact-head
                # evidence cannot be repaired by waiting for a future review.
                # Block it for explicit operator reconciliation rather than
                # leaving an impossible awaiting_review task pending forever.
                if (
                    getattr(evidence, "pr_state", "") == "closed"
                    and getattr(evidence, "merged", False)
                ):
                    tasks[task.task_id] = replace(
                        task, status=TaskStatus.BLOCKED, owner=None,
                        last_error=(
                            "Merged pull request lacks valid exact-head completion evidence; "
                            "operator reconciliation required"
                        ),
                        failure_class=EVIDENCE_STALE,
                    )
                    blocked.append(task.task_id)
                    changed = True
                else:
                    updated = _record_observed_head(
                        task, checkpoint, evidence,
                        _verdict_digest_or_empty(evidence_reader, checkpoint),
                    )
                    if updated is not task:
                        tasks[task.task_id] = updated
                        changed = True
                    pending.append(task.task_id)
                continue

            if getattr(evidence, "review_decision", "") == "changes_requested":
                if is_review_only_repository(task.repository):
                    # There is no execution lane to dispatch a repair into. The
                    # record stays in the review queue: blocking it would remove
                    # the only ledger entry for an open pull request and leave
                    # the queue invariant permanently violated.
                    pending.append(task.task_id)
                    continue
                try:
                    repair = _build_repair_task(task, checkpoint, evidence, tasks)
                    existing = tasks.get(repair.task_id)
                    if existing is not None and not _same_repair_definition(existing, repair):
                        raise ValueError("Repair task identity conflicts with existing ledger history")
                    if existing is None:
                        tasks[repair.task_id] = repair
                        changed = True
                    if repair.task_id not in repairs:
                        repairs.append(repair.task_id)
                except ValueError as exc:
                    tasks[task.task_id] = replace(
                        task, status=TaskStatus.BLOCKED, owner=None,
                        last_error=str(exc)[:1000],
                    )
                    blocked.append(task.task_id)
                    changed = True
                continue

            if completion_evidence_errors(evidence):
                if (
                    getattr(evidence, "pr_state", "") == "closed"
                    and getattr(evidence, "merged", False)
                ):
                    tasks[task.task_id] = replace(
                        task, status=TaskStatus.BLOCKED, owner=None,
                        last_error=(
                            "Merged pull request lacks valid exact-head completion evidence; "
                            "operator reconciliation required"
                        ),
                        failure_class=EVIDENCE_STALE,
                    )
                    blocked.append(task.task_id)
                    changed = True
                else:
                    updated = _record_observed_head(
                        task, checkpoint, evidence,
                        _verdict_digest_or_empty(evidence_reader, checkpoint),
                    )
                    if updated is not task:
                        tasks[task.task_id] = updated
                        changed = True
                    pending.append(task.task_id)
                continue
            tasks[task.task_id] = replace(
                task, status=TaskStatus.COMPLETED, owner=None, last_error="",
            )
            if task.task_id in repairs:
                repairs.remove(task.task_id)
            completed.append(task.task_id)
            changed = True
            # A repaired child represents the same PR and exact base checkpoint.
            # Once its new head is approved, settle the original task lineage too.
            # Validate the complete explicit repair_of chain before completing
            # any ancestor. A broken link, cycle, changed PR or changed PR base
            # must not partially settle the lineage.
            ancestor_ids = []
            ancestor_id = task.repair_of
            seen_ancestors = {task.task_id}
            lineage_valid = True
            while ancestor_id is not None:
                if ancestor_id not in tasks or ancestor_id in seen_ancestors:
                    lineage_valid = False
                    break
                seen_ancestors.add(ancestor_id)
                ancestor = tasks[ancestor_id]
                try:
                    validate_task(ancestor)
                    ancestor_checkpoint = decode_review_checkpoint(ancestor.checkpoint)
                except ValueError:
                    lineage_valid = False
                    break
                if (
                    ancestor.repository != task.repository
                    or ancestor.status is not TaskStatus.AWAITING_REVIEW
                    or ancestor_checkpoint.repository != checkpoint.repository
                    or ancestor_checkpoint.pull_request != checkpoint.pull_request
                    or ancestor_checkpoint.tested_base_sha != checkpoint.tested_base_sha
                ):
                    lineage_valid = False
                    break
                if ancestor.repair_of is not None and ancestor.repair_of not in tasks:
                    lineage_valid = False
                    break
                ancestor_ids.append(ancestor_id)
                ancestor_id = ancestor.repair_of

            if lineage_valid:
                for ancestor_id in ancestor_ids:
                    ancestor = tasks[ancestor_id]
                    tasks[ancestor_id] = replace(
                        ancestor, status=TaskStatus.COMPLETED, owner=None, last_error="",
                    )
                    if ancestor_id in pending:
                        pending.remove(ancestor_id)
                    if ancestor_id in blocked:
                        blocked.remove(ancestor_id)
                    if ancestor_id in repairs:
                        repairs.remove(ancestor_id)
                    completed.append(ancestor_id)


        examined_count = 0
        # A blocked review record whose pull request reached a terminal state has
        # reached its outcome. Blocking only meant this lane could not act (a
        # changes-requested review of a repository with no repair access
        # profile, for example), so it must not stay blocked forever once the
        # pull request closed or merged. Settlement still demands the exact-head
        # approval and required checks the merge gate would demand.
        for task in snapshot.tasks:
            if examined_count >= MAX_BLOCKED_REVIEWS_EXAMINED_PER_PASS:
                break
            if task.status is not TaskStatus.BLOCKED or task.role != REVIEW_ROLE:
                continue
            if selected_repositories is not None and task.repository not in selected_repositories:
                continue
            try:
                checkpoint = decode_review_checkpoint(task.checkpoint)
            except ValueError:
                continue
            examined_count += 1
            try:
                evidence = evidence_reader.read(
                    repository=checkpoint.repository,
                    pull_request=checkpoint.pull_request,
                    tested_base_sha=checkpoint.tested_base_sha,
                    tested_tree_sha=checkpoint.tested_tree_sha,
                    required_checks=checkpoint.required_checks,
                    auditor_logins=checkpoint.auditor_logins,
                    owner_signoff_required=checkpoint.owner_signoff_required,
                    owner_logins=checkpoint.owner_logins,
                )
            except Exception:
                continue
            if getattr(evidence, "pr_state", "") != "closed":
                continue
            merged = getattr(evidence, "merged", False) is True
            if merged and _merged_head_is_trusted(evidence, checkpoint):
                settled = _settle_merged_checkpoint(task, checkpoint, evidence)
            elif is_misrouted_review_only_repair_block(task):
                # The block recorded a repair this repository can never receive,
                # which is a control-plane routing error rather than a verdict on
                # the pull request. Once the pull request is terminal no later
                # pass can use the record, so it settles with what GitHub says.
                settled = replace(
                    task, status=TaskStatus.FAILED, owner=None,
                    last_error=(
                        "Merged pull request lacks valid exact-head completion "
                        "evidence; operator reconciliation required"
                        if merged else
                        "Published pull request was closed without merge "
                        f"(PR #{checkpoint.pull_request})"
                    ),
                    failure_class=EVIDENCE_STALE if merged else PULL_REQUEST_CLOSED,
                )
            else:
                continue
            tasks[task.task_id] = settled
            if task.task_id in blocked:
                blocked.remove(task.task_id)
            outcome = completed if settled.status is TaskStatus.COMPLETED else failed
            if task.task_id not in outcome:
                outcome.append(task.task_id)
            changed = True

        if not changed:
            return snapshot, ReviewReconcileResult(
                tuple(completed), tuple(pending), tuple(blocked), tuple(dict.fromkeys(repairs)),
                tuple(failed),
            )
        original_ids = {item.task_id for item in snapshot.tasks}
        updated = LedgerSnapshot(
            tuple(tasks[item.task_id] for item in snapshot.tasks) +
            tuple(tasks[key] for key in tasks if key not in original_ids),
            snapshot.claims,
        )
        return updated, ReviewReconcileResult(
            tuple(completed), tuple(pending), tuple(blocked), tuple(repairs), tuple(failed),
        )

    _, result, _ = mutate_snapshot(store, reconcile, max_attempts=8)
    return result
