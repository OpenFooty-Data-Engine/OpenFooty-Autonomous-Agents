"""Gated production coordinator cycle wiring trusted control-plane components.

The host orchestrator handles repository reads, provider requests and GitHub
publication. Untrusted patch application and test execution happen only in the
credential-free isolated Docker worker.
"""
from __future__ import annotations

import ast
import base64
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
import hashlib
import logging
import sys
import os
import re
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any, Mapping

from openfooty_agents.contracts.role_contract import REVIEW_ONLY_REPOSITORIES
from openfooty_agents.coordinator.concurrency import map_bounded as _map_bounded
from openfooty_agents.policies.access_policy import (
    APP_PROFILE, ENGINE_PROFILE, SANDBOX_PROFILE, MAX_TARGETS,
    RepositoryAccessProfile, safe_relative, resolve_scoped_path,
)
from openfooty_agents.coordinator.review import (
    REVIEW_ROLE,
    ReviewCheckpoint, decode_review_checkpoint, encode_review_checkpoint,
    is_misrouted_review_only_repair_block, is_self_resolving_review_block,
    is_stale_evidence_review_block, reconcile_review_once,
)
from openfooty_agents.coordinator.runtime import run_cycle
from openfooty_agents.coordinator.runtime_policy import (
    RuntimeConfigurationError, _load_operator_policy, execution_targets,
    load_runtime_policy,
)
from openfooty_agents.coordinator.ledger import mutate_snapshot, recover_expired_claims
from openfooty_agents.coordinator.scheduler import (
    Task, TaskStatus, WorkItem, apply_failure, select_ready_tasks,
)
from openfooty_agents.coordinator.review import repair_is_moot
from openfooty_agents.coordinator.worker import ExecutionOutcome
from openfooty_agents.execution.isolated_worker import run_isolated_patch
from openfooty_agents.integrations.github_completion import GitHubCompletionEvidenceReader
from openfooty_agents.integrations.github_ledger import GitHubContentsLedgerStore
from openfooty_agents.integrations.github_pr_publisher import (
    GitHubPullRequestPublisher, PublishError,
)
from openfooty_agents.providers.code_patch_agent import generate_code_patch_proposal_for_role
from openfooty_agents.providers.code_patch import PatchProposalError
from openfooty_agents.providers.routing import FailureKind
from openfooty_agents.coordinator.github_merge_runtime import API, GitHubAPI, PublisherGitHubAPI, execute_gate, load_policy as load_merge_policy
from openfooty_agents.coordinator.github_request_governor import GitHubRequestGovernor, persist_cooldown_state, restore_cooldowns
from openfooty_agents.coordinator.autonomous_auditor import audit_and_submit_review
from openfooty_agents.recon.scanner import scan_repository



from openfooty_agents.coordinator.completion_executor import (
    CompletionInvestigationExecutor, RoleDispatchingExecutor,
)
from openfooty_agents.coordinator.executor import (
    ProductionExecutor, RepositoryCheckoutError,
    _build_reconnaissance_context, _git_checkout, _remote_head_sha,
    _isolated_execution_diagnostic, _is_transient_auditor_failure,
    _patch_repair_feedback, _safe_patch_agent_value_error,
    _MAX_PATCH_PROPOSAL_ATTEMPTS, _validate_acceptance_contract,
    _PATCH_AGENT_VALUE_ERROR_CATEGORIES, load_review_queue_with_retry,
    select_merge_reconciliation_candidates, select_sandbox_settled_tasks,
)




def _summarize_task_outcome(snapshot, attempted_task_ids: list[str]) -> str:
    """Return the durable task state, not merely whether orchestration exited."""
    if not attempted_task_ids:
        return "idle"
    statuses = {
        task.task_id: task.status
        for task in snapshot.tasks
        if task.task_id in set(attempted_task_ids)
    }
    if len(statuses) != len(set(attempted_task_ids)):
        return "unknown"
    values = set(statuses.values())
    if TaskStatus.FAILED in values:
        return "failed"
    if TaskStatus.BLOCKED in values:
        return "blocked"
    if TaskStatus.RUNNING in values:
        return "running"
    if TaskStatus.QUEUED in values:
        return "retry_pending"
    if TaskStatus.AWAITING_REVIEW in values:
        return "awaiting_review"
    if values == {TaskStatus.COMPLETED}:
        return "completed"
    return "unknown"


def _summarize_coordinator_outcome(snapshot, cycles: list[dict[str, Any]], attempted_task_ids: list[str]) -> str:
    """Include review-only reconciliation when no new dispatch occurred."""
    outcome = _summarize_task_outcome(snapshot, attempted_task_ids)
    if outcome != "idle":
        return outcome
    completed = {
        task_id for cycle in cycles for task_id in cycle.get("review_completed", [])
    }
    pending = {
        task_id for cycle in cycles for task_id in cycle.get("review_pending", [])
    }
    if pending:
        return "awaiting_review"
    if completed:
        return "completed"
    return "idle"



def _record_checkout_failure(store, task: Task) -> None:
    """Consume one bounded attempt when a task's checkout ref no longer exists."""
    from openfooty_agents.coordinator.ledger import LedgerSnapshot

    def record(snapshot):
        current = next(
            (item for item in snapshot.tasks if item.task_id == task.task_id), None,
        )
        if current is None or current.status is not TaskStatus.QUEUED:
            return snapshot, False
        failed = apply_failure(
            current, FailureKind.TRANSIENT,
            "Target repository checkout failed; operator diagnosis may be required",
        )
        return LedgerSnapshot(
            tuple(
                failed if item.task_id == task.task_id else item
                for item in snapshot.tasks
            ),
            snapshot.claims,
        ), True

    mutate_snapshot(store, record, max_attempts=8)


def _append_external_review_candidate(snapshot, task: Task) -> tuple[Any, bool]:
    """Append a new evidence generation without rewriting blocked history.

    Active review records may be refreshed when GitHub evidence changes. A
    blocked/failed record is immutable: changed evidence gets a deterministic
    generation-specific task ID, while identical evidence is never duplicated.
    """
    from openfooty_agents.coordinator.ledger import LedgerSnapshot

    checkpoint = decode_review_checkpoint(task.checkpoint)
    same_pr = []
    for prior in snapshot.tasks:
        # An engineering task carries the checkpoint of the PR it published.
        # Only evidence-review records may be deduplicated or refreshed here,
        # otherwise registering the same PR would rewrite the engineering
        # record's title, work items and checkpoint.
        if prior.role != REVIEW_ROLE or not prior.checkpoint:
            continue
        try:
            prior_checkpoint = decode_review_checkpoint(prior.checkpoint)
        except ValueError:
            continue
        if (
            prior_checkpoint.repository == checkpoint.repository
            and prior_checkpoint.pull_request == checkpoint.pull_request
        ):
            same_pr.append((prior, prior_checkpoint))

    # An exact checkpoint already exists in any state. Do not duplicate or
    # revive an exhausted/blocked historical record on every scheduled pass.
    for prior, prior_checkpoint in same_pr:
        if prior.checkpoint == task.checkpoint and prior.status in (
            TaskStatus.AWAITING_REVIEW, TaskStatus.COMPLETED,
        ):
            return snapshot, False

    # A live review record can move to a newer exact evidence generation.
    # Historical blocked/failed records are deliberately never rewritten.
    active = [
        prior for prior, _ in same_pr
        if prior.status in (TaskStatus.AWAITING_REVIEW, TaskStatus.COMPLETED)
    ]
    if len(active) > 1:
        raise ValueError("Multiple active review records exist for the same pull request")
    if active:
        prior = active[0]
        refreshed = replace(
            prior,
            checkpoint=task.checkpoint,
            work_items=task.work_items,
            title=task.title,
            acceptance_criteria=task.acceptance_criteria,
            status=TaskStatus.AWAITING_REVIEW,
            owner=None,
            last_error="",
        )
        tasks = tuple(
            refreshed if item.task_id == prior.task_id else item
            for item in snapshot.tasks
        )
        return LedgerSnapshot(tasks, snapshot.claims), True

    # A record blocked by a repair dispatch this repository can never receive
    # says nothing about the pull request, so the same exact checkpoint returns
    # to the queue instead of leaving the open pull request unreviewable.
    for prior, _ in same_pr:
        if prior.checkpoint == task.checkpoint and is_misrouted_review_only_repair_block(prior):
            requeued = replace(
                prior, status=TaskStatus.AWAITING_REVIEW, owner=None, last_error="",
            )
            tasks = tuple(
                requeued if item.task_id == prior.task_id else item
                for item in snapshot.tasks
            )
            return LedgerSnapshot(tasks, snapshot.claims), True

    # A record blocked because the evidence moved has no verdict on the pull
    # request, and intake has just rebuilt this exact checkpoint from the live
    # head: base and tree match again, so the record is reviewable. Without this
    # the pull request stays unreviewable for good, because a blocked record is
    # never rewritten and an identical checkpoint never earns a generation.
    # Only the first match returns; duplicate generations stay as history.
    for prior, _ in same_pr:
        if prior.checkpoint == task.checkpoint and is_stale_evidence_review_block(prior):
            requeued = replace(
                prior, status=TaskStatus.AWAITING_REVIEW, owner=None, last_error="",
            )
            tasks = tuple(
                requeued if item.task_id == prior.task_id else item
                for item in snapshot.tasks
            )
            return LedgerSnapshot(tasks, snapshot.claims), True

    task_id = task.task_id
    existing_ids = {prior.task_id for prior in snapshot.tasks}
    if task_id in existing_ids:
        generation = hashlib.sha256(task.checkpoint.encode("utf-8")).hexdigest()[:16]
        task_id = f"{task.task_id}-{generation}"
    if task_id in existing_ids:
        prior = next(item for item in snapshot.tasks if item.task_id == task_id)
        if prior.checkpoint == task.checkpoint:
            return snapshot, False
        raise ValueError("Evidence-generation task ID collision")
    candidate = replace(task, task_id=task_id)
    return LedgerSnapshot(snapshot.tasks + (candidate,), snapshot.claims), True


def _safe_reconciliation_exception_reason(exc: Exception) -> str:
    """Retain fixed GitHub transport/HTTP reason codes without exposing payloads."""
    if not isinstance(exc, RuntimeError):
        return ""
    code = str(exc).split(";", 1)[0]
    if code in {
        "github_api_transport_error",
        "github_api_invalid_json",
        "github_api_expected_list",
        "github_graphql_error",
    }:
        return code
    if re.fullmatch(r"github_api_http_[1-5][0-9]{2}_[a-z_]+", code):
        return code
    return ""


def _close_pr_when_changes_are_already_on_main(
    api: GitHubAPI, prefix: str, number: int, head_sha: str,
    base_sha: str, live_main_sha: str,
) -> dict[str, Any] | None:
    """Close only when every PR-changed path has the identical final blob on main.

    This deliberately prefers false negatives over false positives: incomplete
    file/tree inventories, divergent bases, renames with a surviving old path,
    or any content mismatch leave the PR open for normal reconciliation.
    """
    changed = api.pages(f"{prefix}/pulls/{number}/files?per_page=100")
    if not changed or any(not isinstance(item, dict) for item in changed):
        return None
    paths = [item.get("filename") for item in changed]
    if any(not isinstance(path, str) or not path or path.startswith("/") or ".." in path.split("/") for path in paths):
        return None
    if len(paths) != len(set(paths)):
        return None

    # Only auto-close when the PR's original base is an ancestor of current main.
    comparison = api.get(f"{prefix}/compare/{base_sha}...{live_main_sha}")
    merge_base = (comparison.get("merge_base_commit") or {}).get("sha")
    if merge_base != base_sha or comparison.get("status") not in {"ahead", "identical"}:
        return None

    head_commit = api.get(f"{prefix}/commits/{head_sha}")
    main_commit = api.get(f"{prefix}/commits/{live_main_sha}")
    head_tree_sha = ((head_commit.get("commit") or {}).get("tree") or {}).get("sha", "")
    main_tree_sha = ((main_commit.get("commit") or {}).get("tree") or {}).get("sha", "")
    if not all(isinstance(value, str) and len(value) == 40 for value in (head_tree_sha, main_tree_sha)):
        return None
    head_tree = api.get(f"{prefix}/git/trees/{head_tree_sha}?recursive=1")
    main_tree = api.get(f"{prefix}/git/trees/{main_tree_sha}?recursive=1")
    if head_tree.get("truncated") is not False or main_tree.get("truncated") is not False:
        return None
    head_entries = head_tree.get("tree")
    main_entries = main_tree.get("tree")
    if not isinstance(head_entries, list) or not isinstance(main_entries, list):
        return None
    head_files = {item.get("path"): item for item in head_entries if isinstance(item, dict)}
    main_files = {item.get("path"): item for item in main_entries if isinstance(item, dict)}
    if len(head_files) != len(head_entries) or len(main_files) != len(main_entries):
        return None

    for item in changed:
        path = item["filename"]
        status = item.get("status")
        head_entry, main_entry = head_files.get(path), main_files.get(path)
        if status == "removed":
            if head_entry is not None or main_entry is not None:
                return None
        elif status in {"added", "modified", "renamed", "changed", "copied"}:
            if (
                not isinstance(head_entry, dict) or not isinstance(main_entry, dict)
                or head_entry.get("type") != "blob" or main_entry.get("type") != "blob"
                or head_entry.get("sha") != main_entry.get("sha")
            ):
                return None
        else:
            return None
        previous = item.get("previous_filename")
        if status == "renamed" and (not isinstance(previous, str) or previous in main_files):
            return None

    # Revalidate both moving references immediately before the state-changing call.
    current_main = (api.get(f"{prefix}/branches/main").get("commit") or {}).get("sha")
    current_pr = api.get(f"{prefix}/pulls/{number}")
    if (
        current_main != live_main_sha
        or current_pr.get("state") != "open"
        or (current_pr.get("head") or {}).get("sha") != head_sha
        or (current_pr.get("base") or {}).get("ref") != "main"
        or (current_pr.get("base") or {}).get("sha") != base_sha
    ):
        return None
    closed, _ = api.request(
        "PATCH", f"{API}{prefix}/pulls/{number}", {"state": "closed"},
    )
    if not isinstance(closed, dict) or closed.get("state") != "closed":
        return None
    # A comment is explanatory only; failure to post it must not undo closure.
    try:
        api.request(
            "POST", f"{API}{prefix}/issues/{number}/comments",
            {"body": (
                "Automatically closed as superseded: every file changed by this PR "
                "has the identical final content on the current main branch. "
                f"Verified main commit: {live_main_sha}. No PR changes were merged by this action."
            )},
        )
    except Exception:  # noqa: BLE001 - closure is already confirmed by GitHub
        pass
    return {"status": "closed_as_already_present_on_main", "main_sha": live_main_sha, "changed_files": paths}


REVIEW_ORDER_FAILURE_STATUSES = frozenset({"review_not_ordered", "empty_body_approval"})


def _pull_request_branch_base(api: GitHubAPI, prefix: str, number: int, head: str) -> str:
    """Return the commit the pull request was branched from, when GitHub says so.

    ``base.sha`` is the base branch tip, which moves. The review checkpoint
    records a base, and the completion reader later requires the pull request's
    own first commit to sit on that exact base, so a review taken while the head
    is behind records a base the head does not contain and blocks the record for
    good. Reading the first commit's parent gives the base the head actually
    contains.
    """
    try:
        commits = api.pages(f"{prefix}/pulls/{number}/commits?per_page=100")
    except Exception:  # noqa: BLE001 - an unreadable lineage simply skips the guard
        return ""
    if not isinstance(commits, list) or not commits:
        return ""
    first, last = commits[0], commits[-1]
    parents = first.get("parents", []) if isinstance(first, dict) else []
    if (
        not isinstance(last, dict) or last.get("sha") != head
        or not isinstance(parents, list) or len(parents) != 1
        or not isinstance(parents[0], dict)
    ):
        return ""
    base = parents[0].get("sha", "")
    return base if isinstance(base, str) and len(base) == 40 else ""


def _order_open_pull_request_reviews(
    api: GitHubAPI,
    auditor_api: GitHubAPI,
    policy_path: Path,
    *,
    expected_auditor_login: str,
    executor_login: str = "",
    publisher_logins: tuple[str, ...] = (),
    max_parallel_reviews: int = 1,
    allowed_base: str = "main",
    criteria_by_pull_request: dict[tuple[str, int], tuple[str, ...]] | None = None,
    audit=audit_and_submit_review,
) -> list[dict[str, Any]]:
    """Order an independent review for every open, reviewable pull request.

    Review is deliberately decoupled from CI and from the ledger: a review binds
    to the exact head, while the merge gate separately requires a complete
    successful check inventory and a base-bound workflow run. Waiting for green
    checks before reviewing means a failing check can never get a review, and a
    queued one keeps the pull request invisible to the reviewer.
    """
    raw = json.loads(Path(policy_path).read_text(encoding="utf-8"))
    repositories = tuple(raw.get("review_intake_repositories", ()))
    results: list[dict[str, Any]] = []
    for repository in repositories:
        policy = load_merge_policy(str(policy_path), repository)
        owner, name = repository.split("/", 1)
        prefix = f"/repos/{owner}/{name}"
        for listed in api.pages(f"{prefix}/pulls?state=open&per_page=100"):
            number = listed.get("number")
            if isinstance(number, bool) or not isinstance(number, int) or number < 1:
                continue
            record: dict[str, Any] = {"repository": repository, "pull_request": number}
            try:
                pr = api.get(f"{prefix}/pulls/{number}")
            except Exception as exc:  # noqa: BLE001 - one unreadable PR must not stop the rest
                results.append({**record, "status": "pull_request_unavailable",
                                "reason": type(exc).__name__})
                continue
            if pr.get("state") != "open" or pr.get("merged") is True:
                results.append({**record, "status": "not_open"})
                continue
            if pr.get("draft") is True:
                results.append({**record, "status": "draft_not_reviewable"})
                continue
            base_branch = (pr.get("base") or {}).get("ref", "")
            if base_branch != allowed_base:
                results.append({**record, "status": "waiting_for_allowed_base_branch",
                                "base_branch": str(base_branch)[:120]})
                continue
            head = (pr.get("head") or {}).get("sha", "")
            base_sha = (pr.get("base") or {}).get("sha", "")
            branch_base = _pull_request_branch_base(api, prefix, number, head)
            if branch_base and branch_base != base_sha:
                # Reviewing here would record a base the head does not contain,
                # and the completion reader blocks such a record forever. Intake
                # brings the branch up to date; the next run reviews the new head.
                results.append({**record, "status": "waiting_for_current_base",
                                "head_sha": head})
                continue
            try:
                outcome = audit(
                    api, auditor_api, repository, number, policy,
                    expected_auditor_login=expected_auditor_login,
                    executor_login=executor_login,
                    publisher_logins=publisher_logins,
                    max_parallel_reviews=max_parallel_reviews,
                    acceptance_criteria=(criteria_by_pull_request or {}).get(
                        (repository, number), (),
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - report the reason code, never the text
                results.append({**record, "status": "review_not_ordered",
                                "reason": (str(exc)[:160] or type(exc).__name__)})
                continue
            if outcome.get("status") == "already_reviewed":
                results.append({**record, "status": "already_reviewed",
                                "decision": outcome.get("decision"), "head_sha": head})
                continue
            if outcome.get("stored_body_empty") is True:
                # A bare APPROVED is not evidence a human can act on, so it is
                # reported as a failure instead of a completed review.
                results.append({**record, "status": "empty_body_approval",
                                "decision": outcome.get("decision"), "head_sha": head,
                                "body_bytes": outcome.get("body_bytes")})
                continue
            results.append({**record, "status": "review_ordered",
                            "decision": outcome.get("decision"), "head_sha": head,
                            "body_bytes": outcome.get("body_bytes"),
                            "stored_body_bytes": outcome.get("stored_body_bytes"),
                            "providers": outcome.get("providers"),
                            "finding_count": outcome.get("finding_count")})
    return results


# Merged-PR intake repairs blocked history, not the whole pull-request archive:
# one candidate costs a pull-request read, a commit page and a check inventory,
# and the per-identity request budget cannot carry the full blocked set in one
# pass.
MAX_MERGED_INTAKE_PULL_REQUESTS = 5


def _review_reconciliation_pass(store, review_api, evidence_reader, policy_path, repositories):
    """Discover candidates before spending the rest of the pass on records.

    Both phases draw on one merge-identity budget, so the order decides which
    one starves. Discovery runs first: a pass that runs out of budget while
    settling records still registers the pull requests it found, and a
    registered candidate is picked up by the next pass either way. Record
    reconciliation is the phase that tolerates deferral per record.
    """
    intake = _register_external_review_candidates(
        store, review_api, policy_path,
        include_merged=True, allow_branch_update=False,
    )
    try:
        result = reconcile_review_once(store, evidence_reader, repositories=repositories)
    except RuntimeError as exc:
        if "budget" not in str(exc):
            raise
        return intake, None
    return intake, result


def _register_external_review_candidates(
    store, api: GitHubAPI, policy_path: Path, *,
    include_merged: bool = False, allow_branch_update: bool = True,
) -> list[dict[str, Any]]:
    """Create ledger checkpoints only from independently verifiable exact-head GitHub evidence.

    This is a review-only intake path: it never queues work for an execution agent.
    Open candidates must be non-draft and based on the current allowed branch.
    When include_merged is enabled, closed/merged candidates are checked against
    the immutable PR-head parent rather than the moving current base branch.
    All candidates require a completed PR workflow bound to that base and every
    required check successful on the exact head. High-risk PRs additionally
    require a complete check inventory before registration.
    """
    raw_policy = json.loads(Path(policy_path).read_text(encoding="utf-8"))
    repositories = tuple(raw_policy.get("review_intake_repositories", ()))
    if not repositories:
        return []
    results: list[dict[str, Any]] = []
    blocked_review_prs: dict[str, set[int]] = {}
    active_review_prs: dict[str, set[int]] = {}
    if include_merged:
        # Merged-PR intake exists only to repair already-recorded blocked review
        # history. Read the ledger once so the per-PR GitHub inventory does not
        # spend the whole request budget on PRs with nothing to reconcile. A
        # failed record is terminal for a merged pull request: nothing can be
        # reviewed again, so it is not an intake candidate. A pull request that
        # already carries an awaiting-review record is not a candidate either,
        # which is what lets successive passes advance through the blocked
        # history instead of re-reading the same first slice.
        for prior in store.load().snapshot.tasks:
            if not prior.checkpoint:
                continue
            try:
                prior_checkpoint = decode_review_checkpoint(prior.checkpoint)
            except ValueError:
                continue
            if prior.status is TaskStatus.AWAITING_REVIEW:
                active_review_prs.setdefault(prior_checkpoint.repository, set()).add(
                    prior_checkpoint.pull_request
                )
            elif prior.status is TaskStatus.BLOCKED:
                blocked_review_prs.setdefault(prior_checkpoint.repository, set()).add(
                    prior_checkpoint.pull_request
                )
        for prior_repository, numbers in blocked_review_prs.items():
            numbers -= active_review_prs.get(prior_repository, set())
    for repository in repositories:
        try:
            policy = load_merge_policy(str(policy_path), repository)
            owner, name = repository.split("/", 1)
            prefix = f"/repos/{owner}/{name}"
            stage = "pull_request_list"
            pull_state = "all" if include_merged else "open"
            # Include non-main and draft PRs in the inventory so they receive an
            # explicit waiting reason instead of disappearing from automation.
            pull_requests = api.pages(f"{prefix}/pulls?state={pull_state}&per_page=100")
            fetched_merged = 0
            for listed in pull_requests:
                number = listed.get("number")
                if isinstance(number, bool) or not isinstance(number, int) or number < 1:
                    continue
                if include_merged and fetched_merged >= MAX_MERGED_INTAKE_PULL_REQUESTS:
                    # Each candidate costs a pull-request read, a commit page and
                    # a check inventory, which is more than the per-identity
                    # request budget allows for the whole blocked history. The
                    # rest is examined on later passes.
                    results.append({
                        "repository": repository,
                        "status": "intake_budget_deferred",
                        "remaining_pull_requests": max(
                            0, len(blocked_review_prs.get(repository, set())) - fetched_merged,
                        ),
                    })
                    break
                if include_merged and number not in blocked_review_prs.get(repository, set()):
                    # Only merged PRs are candidates for this repair-only pass.
                    if listed.get("state") == "closed" and listed.get("merged_at") is not None:
                        results.append({
                            "repository": repository, "pull_request": number,
                            "status": "no_blocked_history_to_reconcile",
                        })
                    continue
                stage = "pull_request_snapshot"
                if include_merged:
                    fetched_merged += 1
                try:
                    pr = api.get(f"{prefix}/pulls/{number}")
                    is_merged = pr.get("state") == "closed" and pr.get("merged") is True
                    is_open = pr.get("state") == "open" and pr.get("merged") is not True
                    base_branch = (pr.get("base") or {}).get("ref", "")
                    if include_merged:
                        # The review-only reconciler repairs only already-recorded
                        # merged-PR history; it must not become a broad PR intake job.
                        if not is_merged or base_branch != "main":
                            continue
                    else:
                        if not is_open:
                            continue
                        if pr.get("draft") is True:
                            results.append({
                                "repository": repository, "pull_request": number,
                                "status": "draft_not_reviewable",
                            })
                            continue
                        if base_branch != "main":
                            results.append({
                                "repository": repository, "pull_request": number,
                                "status": "waiting_for_allowed_base_branch",
                                "base_branch": str(base_branch)[:120],
                            })
                            continue
                    head = (pr.get("head") or {}).get("sha", "")
                    base = (pr.get("base") or {}).get("sha", "")
                    if not isinstance(head, str) or len(head) != 40:
                        continue
                    if is_merged:
                        # The final commit may be several commits ahead of the
                        # tested base. GitHub returns PR commits oldest-first;
                        # the first PR commit's sole parent is the branch base.
                        pr_commits = api.pages(
                            f"{prefix}/pulls/{number}/commits?per_page=100",
                        )
                        first_commit = pr_commits[0] if pr_commits else {}
                        last_commit = pr_commits[-1] if pr_commits else {}
                        parents = first_commit.get("parents", [])
                        if (
                            last_commit.get("sha") != head
                            or not isinstance(parents, list) or len(parents) != 1
                            or not isinstance(parents[0], dict)
                        ):
                            results.append({
                                "repository": repository, "pull_request": number,
                                "status": "invalid_merged_commit_lineage",
                            })
                            continue
                        base = parents[0].get("sha", "")
                        if not isinstance(base, str) or len(base) != 40:
                            results.append({
                                "repository": repository, "pull_request": number,
                                "status": "invalid_merged_commit_lineage",
                            })
                            continue
                    else:
                        if not isinstance(base, str) or len(base) != 40:
                            continue
                        stage = "base_branch_snapshot"
                        live_base = api.get(f"{prefix}/branches/main").get("commit", {}).get("sha", "")
                        if not isinstance(live_base, str) or len(live_base) != 40:
                            results.append({
                                "repository": repository, "pull_request": number,
                                "status": "current_base_unavailable",
                            })
                            continue
                        if base != live_base:
                            superseded = _close_pr_when_changes_are_already_on_main(
                                api, prefix, number, head, base, live_base,
                            )
                            if superseded is not None:
                                results.append({
                                    "repository": repository, "pull_request": number,
                                    **superseded,
                                })
                                continue
                            head_repository = ((pr.get("head") or {}).get("repo") or {}).get("full_name", "")
                            if allow_branch_update and head_repository == repository and pr.get("mergeable") is True:
                                stage = "branch_update"
                                api.request(
                                    "PUT", f"{API}{prefix}/pulls/{number}/update-branch",
                                    {"expected_head_sha": head},
                                )
                                results.append({
                                    "repository": repository, "pull_request": number,
                                    "status": "base_update_requested",
                                })
                            else:
                                results.append({
                                    "repository": repository, "pull_request": number,
                                    "status": "waiting_for_current_base",
                                })
                            continue
                    # base.sha tracks the base branch tip, so it matches live main
                    # even when the head was branched before that tip existed. A
                    # checkpoint taken then records a base the head does not
                    # contain, and every later evidence read reports the review as
                    # stale after the merge. Bring the branch up to date first.
                    if not is_merged and pr.get("mergeable_state") == "behind":
                        head_repository = ((pr.get("head") or {}).get("repo") or {}).get("full_name", "")
                        if allow_branch_update and head_repository == repository and pr.get("mergeable") is True:
                            stage = "branch_update"
                            api.request(
                                "PUT", f"{API}{prefix}/pulls/{number}/update-branch",
                                {"expected_head_sha": head},
                            )
                            results.append({
                                "repository": repository, "pull_request": number,
                                "status": "base_update_requested",
                            })
                        else:
                            results.append({
                                "repository": repository, "pull_request": number,
                                "status": "waiting_for_current_base",
                            })
                        continue
                    if not is_merged and pr.get("mergeable") is False:
                        continue
                    existing = store.load().snapshot
                    matching = []
                    for task in existing.tasks:
                        if (
                            task.role == REVIEW_ROLE
                            and task.status in (TaskStatus.AWAITING_REVIEW, TaskStatus.COMPLETED)
                            and task.checkpoint
                        ):
                            try:
                                checkpoint = decode_review_checkpoint(task.checkpoint)
                            except ValueError:
                                continue
                            if checkpoint.repository == repository and checkpoint.pull_request == number:
                                matching.append(task)
                    if len(matching) > 1:
                        results.append({"repository": repository, "pull_request": number, "status": "ambiguous_existing_checkpoints"})
                        continue

                    # Register every eligible open PR for independent review as soon
                    # as its exact head/tree can be inspected. CI completion is
                    # deliberately NOT an intake prerequisite: the auditor can
                    # review while checks are queued/running/failed. The guarded
                    # merge gate independently requires a complete, successful
                    # exact-head check inventory and a base-bound workflow run.
                    # This prevents an open PR from disappearing from review
                    # automation merely because CI has not finished yet.

                    stage = "changed_file_inventory"
                    changed = api.pages(f"{prefix}/pulls/{number}/files?per_page=100")
                    paths = tuple(item.get("filename", "") for item in changed if isinstance(item.get("filename"), str))
                    if not paths or len(paths) != len(set(paths)):
                        results.append({"repository": repository, "pull_request": number, "status": "invalid_changed_file_inventory"})
                        continue
                    stage = "head_tree_snapshot"
                    tree = api.get(f"{prefix}/commits/{head}").get("commit", {}).get("tree", {}).get("sha", "")
                    if not isinstance(tree, str) or len(tree) != 40:
                        results.append({"repository": repository, "pull_request": number, "status": "missing_head_tree"})
                        continue
                    checkpoint = encode_review_checkpoint(ReviewCheckpoint(
                        repository=repository, pull_request=number,
                        tested_base_sha=base, tested_tree_sha=tree,
                        required_checks=tuple(policy.required_checks),
                        auditor_logins=tuple(policy.auditor_logins),
                    ))
                    task_id = f"external-pr-review-{name.lower()}-{number}"
                    task = Task(
                        task_id=task_id, repository=repository,
                        title=f"Independent review and guarded merge for PR #{number}",
                        priority=1,
                        work_items=(WorkItem(
                            item_id=f"review-pr-{number}",
                            title=f"Review exact GitHub PR snapshot #{number}",
                            paths=paths,
                            acceptance_criteria=(
                                "Review only the exact PR head and base recorded in the checkpoint",
                                "Require every configured check to pass on the exact PR head",
                                "Require an independent auditor approval on the exact PR head",
                                "Resolve all review threads before any merge",
                                "Never execute agent work or change production dispatch",
                            ),
                        ),),
                        acceptance_criteria=(
                            "This is a review-only ledger record created from live GitHub evidence",
                            "The exact PR head tree and base SHA must remain unchanged",
                            "The guarded merge gate is the only component permitted to merge",
                        ),
                        status=TaskStatus.AWAITING_REVIEW,
                        checkpoint=checkpoint,
                        role=REVIEW_ROLE,
                        max_attempts=1,
                    )
                    stage = "ledger_registration"
                    _, registered, _ = mutate_snapshot(
                        store, lambda snapshot: _append_external_review_candidate(snapshot, task),
                    )
                    results.append({
                        "repository": repository, "pull_request": number,
                        "status": "registered_for_independent_review" if registered else "already_registered",
                        "task_id": task_id,
                    })
                except Exception as exc:
                    safe_reason = _safe_reconciliation_exception_reason(exc)
                    results.append({
                        "repository": repository, "pull_request": number,
                        "status": "registration_blocked",
                        "stage": stage,
                        "reason": safe_reason or type(exc).__name__,
                    })
        except Exception as exc:
            results.append({"repository": repository, "status": "repository_intake_blocked", "reason": type(exc).__name__})
    return results


def _has_exact_head_auditor_approval(
    read_api: GitHubAPI, repository: str, number: int, policy, *,
    merge_api: GitHubAPI | None = None,
    executor_login: str = "", publisher_logins: tuple[str, ...] = (),
) -> bool:
    """Return true only for a latest, independent, allowlisted approval on the live PR head.

    This avoids making an already-completed human auditor review depend on the
    availability of the model-review credential. execute_gate re-collects all
    evidence and remains the sole merge authority.
    """
    owner, name = repository.split("/", 1)
    pr = read_api.get(f"/repos/{owner}/{name}/pulls/{number}")
    head_sha = (pr.get("head") or {}).get("sha", "")
    if pr.get("state") != "open" or pr.get("draft") is True or pr.get("merged") is True:
        return False
    if not isinstance(head_sha, str) or len(head_sha) != 40:
        return False
    merge_profile = (merge_api or read_api).get("/user") or {}
    merge_login = merge_profile.get("login", "")
    excluded = {
        str((pr.get("user") or {}).get("login", "")).casefold(),
        executor_login.casefold(),
        str(merge_login).casefold(),
    }
    excluded.update(login.casefold() for login in publisher_logins if isinstance(login, str))
    reviews = read_api.pages(f"/repos/{owner}/{name}/pulls/{number}/reviews?per_page=100")
    latest = {}
    for review in reviews:
        login = str((review.get("user") or {}).get("login", "")).casefold()
        submitted = review.get("submitted_at") or ""
        if not login or not submitted:
            continue
        if login not in latest or submitted >= (latest[login].get("submitted_at") or ""):
            latest[login] = review
    trusted = {login.casefold() for login in policy.auditor_logins}
    return any(
        login in trusted and login not in excluded
        and review.get("state") == "APPROVED"
        and review.get("commit_id") == head_sha
        for login, review in latest.items()
    )


def _configure_publisher_identity(publisher_token: str, secondary_publisher_token: str = "") -> str:
    """Verify the active publisher identity, using backup only on rate limits."""
    if not isinstance(publisher_token, str) or not publisher_token.strip():
        raise RuntimeConfigurationError("A target-repository publisher credential is required")
    if secondary_publisher_token.strip():
        api = PublisherGitHubAPI(
            publisher_token, secondary_publisher_token,
            expected_primary_login=(os.environ.get("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN", "").strip() or "jacksonader003-ship-it"),
            expected_secondary_login=(os.environ.get("OPENFOOTY_EXPECTED_SECONDARY_PUBLISHER_LOGIN", "").strip() or "Cyber-Ghorst"),
        )
        login = api.verify_identity()
    else:
        profile = GitHubAPI(publisher_token).get("/user") or {}
        login = profile.get("login", "")
    if not isinstance(login, str) or not login.strip():
        raise RuntimeConfigurationError("Publisher credential identity is unavailable")
    expected = (
        (os.environ.get("OPENFOOTY_EXPECTED_SECONDARY_PUBLISHER_LOGIN", "").strip() or "Cyber-Ghorst").strip()
        if secondary_publisher_token.strip() and api.fallback_used
        else os.environ.get("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN", "").strip()
    )
    if expected and expected.casefold() != login.casefold():
        raise RuntimeConfigurationError("Publisher credential does not match the verified workflow identity")
    os.environ["OPENFOOTY_TASK_EXECUTOR_LOGIN"] = login
    return login


def _persist_github_cooldown_state(state_store, governor) -> str:
    """Compatibility wrapper for the shared cooldown persistence helper."""
    return persist_cooldown_state(state_store, governor)



_AUDITOR_FAILURE_PROVIDERS = (
    "ai_gateway", "cloudflare", "gemini", "gemini_live", "kilo",
    "nvidia", "openrouter", "runcrate",
)

_AUDITOR_FAILURE_KINDS = (
    "quota_exhausted", "invalid_output", "configuration", "transient",
    "permission", "refusal", "cooldown", "unknown",
)

_AUDITOR_FAILURE_MAX_LENGTH = 72


def _alternation(values: tuple[str, ...]) -> str:
    return "(?:" + "|".join(sorted(values, key=len, reverse=True)) + ")"


_PROVIDER = _alternation(_AUDITOR_FAILURE_PROVIDERS)
_KIND = _alternation(_AUDITOR_FAILURE_KINDS)
# One attempt: the lane asked to review, the provider that actually reported,
# the failure kind, and an optional HTTP status. Attempts are joined by "_".
_AUDITOR_FAILURE_ATTEMPT = (
    _PROVIDER + r"(?:_via_" + _PROVIDER + r")?_" + _KIND + r"(?:_[1-5][0-9]{2})?"
)
_AUDITOR_FAILURE_CODE = re.compile(
    r"auditor_provider_unavailable_"
    r"(?:" + _AUDITOR_FAILURE_ATTEMPT + r"_){0,7}"
    + _AUDITOR_FAILURE_ATTEMPT
)


def _safe_merge_reconciliation_error(exc: Exception) -> str:
    """Name the merge-reconciliation failure without echoing an API response.

    Reporting only the exception class made every outage look identical. The
    merge runtime raises fixed snake-case messages, so keep those and reduce
    anything carrying response text to the class name.
    """
    name = type(exc).__name__
    text = str(exc).strip()
    if not re.fullmatch(r"[A-Za-z0-9_ -]{1,64}", text):
        return name
    return name + "_" + re.sub(r"[ -]+", "_", text)


def _safe_auditor_provider_failure_code(detail: str) -> str:
    """Retain the normalized failing provider/category without exposing payloads.

    The auditor builds this code from allowlisted atoms only, so the whole
    suffix is kept: a lane can report several attempts, and a
    ``<lane>_via_<provider>`` pair is what proves a fallback failed on another
    provider's behalf. Anything that does not parse as those atoms is dropped,
    which keeps SDK messages, prompts and credentials out of reconciliation
    output.
    """
    if not isinstance(detail, str):
        return ""
    prefix = "auditor_provider_unavailable_"
    if not detail.startswith(prefix):
        return ""
    body = detail[len(prefix):]
    if not body or len(body) > _AUDITOR_FAILURE_MAX_LENGTH:
        return ""
    return body if _AUDITOR_FAILURE_CODE.fullmatch(detail) else ""


_RUNTIME_CONFIGURATION_ERROR_REASONS = {
    "Runtime policy must be valid JSON": "runtime_policy_invalid_json",
    "Runtime policy schema is invalid": "runtime_policy_schema_invalid",
    "A unique trusted task submitter allowlist is required": "runtime_policy_submitter_allowlist_invalid",
    "A unique trusted auditor allowlist is required": "runtime_policy_auditor_allowlist_invalid",
    "At least one target repository policy is required": "runtime_policy_no_repositories",
    "Runtime policy includes an unapproved repository": "runtime_policy_unapproved_repository",
    "Runtime policy assigns an execution profile to a review-only repository": "runtime_policy_review_only_profile",
    "A multi-repository policy must name execution_targets": "runtime_policy_execution_targets_required",
    "Execution targets must be a unique non-empty list": "runtime_policy_execution_targets_invalid",
    "Execution targets need a reviewed repository policy": "runtime_policy_execution_target_unknown",
    "Execution targets must be approved repositories": "runtime_policy_execution_target_unapproved",
    "Review-only repositories cannot be execution targets": "runtime_policy_execution_target_review_only",
    "A target-repository publisher credential is required": "publisher_credential_missing",
    "Publisher credential identity is unavailable": "publisher_identity_unavailable",
    "Publisher credential does not match the verified workflow identity": "publisher_identity_mismatch",
}

_RUNTIME_CONFIGURATION_ERROR_PREFIXES = (
    ("Execution policy is invalid for ", "runtime_policy_execution_profile_invalid"),
    ("Required checks are invalid for ", "runtime_policy_required_checks_invalid"),
    ("Trusted test commands are invalid for ", "runtime_policy_test_commands_invalid"),
    ("Command timeout is invalid for ", "runtime_policy_timeout_invalid"),
    ("Owner sign-off policy is invalid for ", "runtime_policy_owner_signoff_invalid"),
    ("Owner login allowlist is invalid for ", "runtime_policy_owner_logins_invalid"),
    ("Required owner sign-off needs owner logins for ", "runtime_policy_owner_signoff_missing_logins"),
    ("Allowed paths are invalid for ", "runtime_policy_allowed_paths_invalid"),
)


def _safe_runtime_configuration_reason(exc: RuntimeConfigurationError) -> str:
    """Map a fixed configuration error to a bounded, content-free reason code."""
    message = str(exc)
    reason = _RUNTIME_CONFIGURATION_ERROR_REASONS.get(message)
    if reason:
        return reason
    for prefix, code in _RUNTIME_CONFIGURATION_ERROR_PREFIXES:
        if message.startswith(prefix):
            return code
    return "unclassified_runtime_configuration_error"


def _policy_bound(key: str) -> int:
    """Read an owner concurrency bound, defaulting to one without a policy."""
    raw = os.environ.get("OPENFOOTY_RUNTIME_POLICY_JSON", "").strip()
    if not raw:
        return 1
    return load_runtime_policy(raw)[key]


_TASK_OUTCOME_MARKER = "<!-- openfooty-task-outcome -->"
_MAX_OUTCOME_REPORTS_PER_CYCLE = 5


def _task_pull_request(task) -> tuple[str, int] | None:
    """Return the pull request a task published, when its checkpoint names one."""
    if not getattr(task, "checkpoint", ""):
        return None
    try:
        checkpoint = decode_review_checkpoint(task.checkpoint)
    except Exception:  # noqa: BLE001 - an unreadable checkpoint simply has no PR to name
        return None
    return checkpoint.repository, checkpoint.pull_request


def _outcome_comment(task_id: str, pull_request: tuple[str, int] | None) -> str:
    lines = [
        _TASK_OUTCOME_MARKER,
        f"Task `{task_id}` completed.",
    ]
    if pull_request is not None:
        repository, number = pull_request
        lines.append(
            f"The change was published as {repository}#{number} and the guarded merge gate merged it."
        )
    lines.append(
        "Closing this issue: the coordinator has finished the work it was asked to do. "
        "Reopen it if the result does not meet the acceptance criteria above."
    )
    return "\n\n".join(lines)


def _report_completed_task_outcomes(
    api, snapshot, repository: str, *, limit: int = _MAX_OUTCOME_REPORTS_PER_CYCLE,
) -> list[dict[str, Any]]:
    """Tell each submitter what happened to the task they filed.

    A task issue otherwise receives one comment, "queued", and nothing else, so
    whoever filed it cannot tell a merged change from a silent stall. Completed
    tasks are reported once and the issue is closed, so later cycles skip it
    without reading comments.
    """
    if not isinstance(repository, str) or "/" not in repository:
        return []
    results: list[dict[str, Any]] = []
    for task in getattr(snapshot, "tasks", ()) or ():
        if len(results) >= limit:
            break
        task_id = getattr(task, "task_id", "")
        if not isinstance(task_id, str) or not task_id.startswith("issue-"):
            continue
        if getattr(task, "status", None) is not TaskStatus.COMPLETED:
            continue
        number = task_id[len("issue-"):]
        if not number.isdigit():
            continue
        pull_request = _task_pull_request(task)
        try:
            issue = api.get(f"/repos/{repository}/issues/{number}")
            if not isinstance(issue, dict) or issue.get("state") != "open":
                continue
            comments = api.pages(f"/repos/{repository}/issues/{number}/comments?per_page=100")
            if any(_TASK_OUTCOME_MARKER in (item.get("body") or "") for item in comments):
                continue
            api.request(
                "POST", f"{API}/repos/{repository}/issues/{number}/comments",
                {"body": _outcome_comment(task_id, pull_request)},
            )
            api.request(
                "PATCH", f"{API}/repos/{repository}/issues/{number}",
                {"state": "closed", "state_reason": "completed"},
            )
        except Exception as exc:  # noqa: BLE001 - a report must never fail the cycle
            results.append({
                "task_id": task_id, "issue": number,
                "status": "report_failed", "reason": type(exc).__name__,
            })
            continue
        results.append({
            "task_id": task_id, "issue": number, "status": "reported",
            "pull_request": None if pull_request is None else f"{pull_request[0]}#{pull_request[1]}",
        })
    return results

def _produced_task_criteria(snapshot) -> dict[tuple[str, int], tuple[str, ...]]:
    """Map each pull request to the acceptance criteria of the task that produced it.

    A review task carries the review process's own criteria, so only the
    producing engineering task can say what the change was supposed to achieve.
    """
    mapping: dict[tuple[str, int], tuple[str, ...]] = {}
    for item in getattr(snapshot, "tasks", ()) or ():
        if getattr(item, "role", "") == REVIEW_ROLE or not getattr(item, "checkpoint", ""):
            continue
        try:
            checkpoint = decode_review_checkpoint(item.checkpoint)
        except Exception:  # noqa: BLE001 - a malformed checkpoint has no criteria to offer
            continue
        key = (checkpoint.repository, checkpoint.pull_request)
        criteria = getattr(item, "acceptance_criteria", ()) or ()
        if criteria and key not in mapping:
            mapping[key] = tuple(criteria)
    return mapping


def _reconcile_review_candidate(
    task, *, allow_merge: bool, api, review_api, auditor_api,
    expected_auditor: str, publisher_logins: tuple[str, ...],
    policy_path, ledger_token: str | None, max_parallel_reviews: int = 1,
    produced_criteria: dict[tuple[str, int], tuple[str, ...]] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Reconcile one awaiting-review task; return its decisions and a stop flag."""
    decisions: list[dict[str, Any]] = []
    try:
        checkpoint = decode_review_checkpoint(task.checkpoint)
        policy = load_merge_policy(str(policy_path), checkpoint.repository)
        execute = allow_merge and policy.enabled is True and policy.dry_run is False

        # Ledger checkpoints can outlive their pull requests. Never ask for
        # reviews or attempt a merge on a PR that GitHub has already closed:
        # GitHub rejects reviewer requests on closed PRs with HTTP 403.
        live_pr = review_api.get(
            f"/repos/{checkpoint.repository.split('/', 1)[0]}/"
            f"{checkpoint.repository.split('/', 1)[1]}/pulls/{checkpoint.pull_request}"
        )
        if live_pr.get("merged") is True:
            decisions.append({
                "task_id": task.task_id,
                "repository": checkpoint.repository,
                "pull_request": checkpoint.pull_request,
                "status": "already_merged",
                "merged": True,
            })
            return decisions, False
        if live_pr.get("state") != "open":
            decisions.append({
                "task_id": task.task_id,
                "repository": checkpoint.repository,
                "pull_request": checkpoint.pull_request,
                "status": "closed_without_merge",
                "merged": False,
                "reason": "pull_request_closed_without_merge",
            })
            return decisions, False

        live_base_info = live_pr.get("base") or {}
        if live_pr.get("draft") is True:
            decisions.append({
                "task_id": task.task_id,
                "repository": checkpoint.repository,
                "pull_request": checkpoint.pull_request,
                "status": "draft_not_reviewable",
                "merged": False,
            })
            return decisions, False
        allowed_base_branches = getattr(policy, "allowed_base_branches", ("main",))
        if live_base_info.get("ref") not in allowed_base_branches:
            decisions.append({
                "task_id": task.task_id,
                "repository": checkpoint.repository,
                "pull_request": checkpoint.pull_request,
                "status": "waiting_for_allowed_base_branch",
                "base_branch": str(live_base_info.get("ref", ""))[:120],
                "merged": False,
            })
            return decisions, False
        if live_base_info.get("ref") == "main":
            live_main_sha = (
                review_api.get(
                    f"/repos/{checkpoint.repository.split('/', 1)[0]}/"
                    f"{checkpoint.repository.split('/', 1)[1]}/branches/main"
                ).get("commit") or {}
            ).get("sha", "")
            base_sha = live_base_info.get("sha", "")
            head_sha = (live_pr.get("head") or {}).get("sha", "")
            if (
                isinstance(live_main_sha, str) and len(live_main_sha) == 40
                and isinstance(base_sha, str) and len(base_sha) == 40
                and isinstance(head_sha, str) and len(head_sha) == 40
                and base_sha != live_main_sha
            ):
                superseded = _close_pr_when_changes_are_already_on_main(
                    review_api,
                    f"/repos/{checkpoint.repository.split('/', 1)[0]}/"
                    f"{checkpoint.repository.split('/', 1)[1]}",
                    checkpoint.pull_request,
                    head_sha,
                    base_sha,
                    live_main_sha,
                )
                if superseded is not None:
                    decisions.append({
                        "task_id": task.task_id,
                        "repository": checkpoint.repository,
                        "pull_request": checkpoint.pull_request,
                        **superseded,
                    })
                    return decisions, False

        audit_result = None
        if _has_exact_head_auditor_approval(
            review_api, checkpoint.repository, checkpoint.pull_request, policy,
            merge_api=review_api,
            executor_login=os.environ.get("OPENFOOTY_TASK_EXECUTOR_LOGIN", ""),
            publisher_logins=publisher_logins,
        ):
            audit_result = {"status": "existing_exact_head_approval_only", "decision": "approved"}
        elif allow_merge:
            # Merge reconciliation is deliberately read-only with respect to
            # independent reviews. It must never launch a second model review:
            # the review-only dispatcher owns that operation. Without a fresh
            # exact-head approval, leave the PR pending for that dispatcher.
            audit_result = {
                "status": "waiting_for_exact_head_auditor_approval",
                "decision": "pending",
            }
        elif auditor_api is not None:
            # Review-only dispatch owns new independent reviews. It must run
            # regardless of merge policy because this mode never merges.
            audit_result = audit_and_submit_review(
                review_api, auditor_api, checkpoint.repository, checkpoint.pull_request,
                policy, expected_auditor_login=expected_auditor,
                executor_login=os.environ.get("OPENFOOTY_TASK_EXECUTOR_LOGIN", ""),
                publisher_logins=publisher_logins,
                max_parallel_reviews=max_parallel_reviews,
                acceptance_criteria=(produced_criteria or {}).get(
                    (checkpoint.repository, checkpoint.pull_request), (),
                ),
            )
        else:
            audit_result = {"status": "auditor_credential_unavailable"}
        if audit_result.get("status") == "auditor_credential_unavailable":
            decisions.append({
                "task_id": task.task_id, "repository": checkpoint.repository,
                "pull_request": checkpoint.pull_request, "status": "blocked",
                "reason": "auditor_credential_unavailable", "merged": False,
                "autonomous_review": audit_result,
            })
            return decisions, False
        if audit_result.get("decision") == "pending":
            decisions.append({
                "task_id": task.task_id, "repository": checkpoint.repository,
                "pull_request": checkpoint.pull_request,
                "status": "waiting_for_exact_head_auditor_approval",
                "merged": False, "merge_attempted": False,
                "autonomous_review": audit_result,
            })
            return decisions, False
        if audit_result.get("decision") in {"changes_requested", "request_changes"}:
            decisions.append({
                "task_id": task.task_id,
                "repository": checkpoint.repository,
                "pull_request": checkpoint.pull_request,
                "status": "changes_requested_waiting_for_repair",
                "merged": False,
                "autonomous_review": audit_result,
            })
            return decisions, False
        if not allow_merge:
            decisions.append({
                "task_id": task.task_id, "repository": checkpoint.repository,
                "pull_request": checkpoint.pull_request,
                "status": "review_submitted" if audit_result.get("status") == "submitted" else "review_already_present",
                "merged": False, "autonomous_review": audit_result,
                "merge_attempted": False,
            })
            return decisions, False
        result = execute_gate(
            api, checkpoint.repository, checkpoint.pull_request, policy,
            execute=execute, ledger_token=ledger_token,
            evidence_api=review_api, review_api=review_api,
        )
        decision = result["decision"]["decision"]
        decisions.append({
            "task_id": task.task_id,
            "repository": checkpoint.repository,
            "pull_request": checkpoint.pull_request,
            "eligible": bool(decision.get("eligible")),
            "merged": bool(result.get("merged")),
            "autonomous_review": audit_result,
            "audit_id": str(decision.get("audit_id", "")),
            "reasons": list(decision.get("reasons", ())),
        })
    except Exception as exc:  # noqa: BLE001 - never expose raw API/provider payloads
        # Auditor and checkpoint validators use fixed machine-readable error
        # codes. Preserve only that constrained form so credential/config
        # failures can be repaired without leaking provider or API content.
        detail = str(exc).strip()
        if "rate_limited" in detail:
            safe_code = "github_api_rate_limited"
        elif detail == "publisher_rate_limit_fallback_unavailable":
            safe_code = "publisher_rate_limit_fallback_unavailable"
        else:
            safe_code = (
                detail if 1 <= len(detail) <= 80
                and all(char.islower() or char.isdigit() or char == "_" for char in detail)
                else ""
            )
        if _is_transient_auditor_failure(detail):
            # A model outage is not an approval and cannot reach the merge
            # gate. Record it as deferred, not a hard failure: the next
            # scheduled reconciliation cycle will retry the still-open PR.
            # Preserve only the auditor's allowlisted provider/category code
            # so operators can distinguish a Gemini outage from Cloudflare
            # without logging SDK messages, prompts, or credential material.
            provider_failure_code = _safe_auditor_provider_failure_code(detail)
            decisions.append({
                "task_id": task.task_id,
                "status": "deferred",
                "reason": "auditor_provider_temporarily_unavailable",
                "reason_code": "auditor_transient_retry_next_cycle",
                **({"provider_failure_code": provider_failure_code}
                   if provider_failure_code else {}),
                "retry_on_next_cycle": True,
                "merged": False,
            })
        else:
            decisions.append({
                "task_id": task.task_id,
                "status": "blocked",
                "reason": f"merge_gate_{type(exc).__name__}",
                **({"reason_code": safe_code} if safe_code else {}),
            })
        # Once the shared request governor defers work, stop this cycle.
        # Repeated attempts cannot succeed until the next cycle and only
        # produce misleading per-PR failures.
        if detail.startswith((
            "github_api_request_budget_",
            "github_api_identity_request_budget_",
        )):
            return decisions, True

    return decisions, False


def _reconnaissance_scanner(
    *, store, read_token: str,
    reconnaissance_reports: dict[str, Any],
    scanned_reports: dict[tuple[str, str], dict[str, Any]] | None = None,
):
    """Scan each task's base once per run and reuse reports by commit.

    A run scans in up to five cycles, and consecutive cycles usually see the
    same branch head. A ref lookup costs one round trip, while a shallow clone
    plus a full tree walk costs seconds, so an unchanged commit is answered
    from the cache without touching the filesystem.
    """
    reports_by_commit = scanned_reports if scanned_reports is not None else {}

    def reconnaissance(task):
        scan_ref = task.repair_branch if task.repair_pull_request is not None else "main"
        try:
            head_sha = _remote_head_sha(task.repository, read_token, ref=scan_ref)
        except RepositoryCheckoutError:
            # A repair whose branch was deleted (its PR merged) must burn a
            # bounded attempt instead of aborting every repair run.
            _record_checkout_failure(store, task)
            return None
        cached = reports_by_commit.get((task.repository, head_sha))
        if cached is not None:
            if task.repair_pull_request is None or head_sha == task.repair_head_sha:
                reconnaissance_reports[task.task_id] = cached
            return cached
        with tempfile.TemporaryDirectory(prefix="openfooty-agent-recon-") as temp:
            checkout = Path(temp) / "checkout"
            try:
                scanned_sha = _git_checkout(task.repository, read_token, checkout, ref=scan_ref)
            except RepositoryCheckoutError:
                _record_checkout_failure(store, task)
                return None
            report = scan_repository(checkout)
        reports_by_commit[(task.repository, scanned_sha)] = report
        # A repair that already landed moves the branch head. The executor's
        # own guard turns that mismatch into a bounded transient outcome, but a
        # report scanned from the moved head must not be cached under a task
        # that still names the old one.
        if task.repair_pull_request is None or scanned_sha == task.repair_head_sha:
            reconnaissance_reports[task.task_id] = report
        return report

    return reconnaissance


def _self_clearing_block_pull_requests(tasks) -> set[tuple[str, int]]:
    """Pull requests whose only remaining record is a block that clears itself."""
    cleared: set[tuple[str, int]] = set()
    for task in tasks:
        if not task.checkpoint or not is_self_resolving_review_block(task):
            continue
        try:
            checkpoint = decode_review_checkpoint(task.checkpoint)
        except ValueError:
            continue
        cleared.add((checkpoint.repository, checkpoint.pull_request))
    return cleared


def _run_guarded_merge_reconciliation(
    store,
    *,
    ledger_token: str,
    target_token: str,
    auditor_token: str,
    policy_path: Path,
    review_token: str = "",
    secondary_review_token: str = "",
    publisher_api: PublisherGitHubAPI | None = None,
    allow_merge: bool = True,
    governor: GitHubRequestGovernor | None = None,
    max_parallel_audits: int = 1,
    max_parallel_reviews: int = 1,
) -> list[dict[str, Any]]:
    """Audit exact PR heads; merge only when explicitly enabled by the caller."""
    if (
        isinstance(max_parallel_audits, bool)
        or not isinstance(max_parallel_audits, int)
        or not 1 <= max_parallel_audits <= 3
    ):
        raise ValueError("max_parallel_audits must be an integer between 1 and 3")
    if (
        isinstance(max_parallel_reviews, bool)
        or not isinstance(max_parallel_reviews, int)
        or not 1 <= max_parallel_reviews <= 3
    ):
        raise ValueError("max_parallel_reviews must be an integer between 1 and 3")
    if allow_merge and not target_token.strip():
        return [{"status": "skipped", "reason": "target_merge_credential_missing"}]
    if not review_token.strip() and publisher_api is None:
        return [{"status": "skipped", "reason": "publisher_evidence_credential_missing"}]
    # One request governor is shared across ledger, publisher, auditor, and
    # merge clients for this reconciliation cycle. Cooldowns are identity-scoped.
    governor = governor or GitHubRequestGovernor()
    store.governor = governor
    store.identity_label = "ledger"
    cooldown_store = (
        GitHubContentsLedgerStore(
            token=ledger_token, path="state/github-api-cooldowns.json",
            governor=governor, identity_label="ledger",
        ) if isinstance(store, GitHubContentsLedgerStore) else None
    )
    cooldown_state_load = (
        restore_cooldowns(cooldown_store, governor)
        if cooldown_store is not None else "skipped_non_github_ledger_store"
    )
    if cooldown_state_load not in ("loaded", "skipped_non_github_ledger_store"):
        return [{
            "status": "blocked",
            "reason": "github_cooldown_state_unavailable",
            "cooldown_state": cooldown_state_load,
        }]
    if publisher_api is not None:
        publisher_api.governor = governor
    # Read-side evidence and review always use the publisher identity; the
    # dedicated merge credential is reserved for the final guarded PUT.
    review_api = publisher_api or PublisherGitHubAPI(
        review_token, secondary_review_token,
        expected_primary_login=(os.environ.get("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN", "").strip() or "jacksonader003-ship-it"),
        expected_secondary_login=(os.environ.get("OPENFOOTY_EXPECTED_SECONDARY_PUBLISHER_LOGIN", "").strip() or "Cyber-Ghorst"),
        governor=governor,
    )
    if not isinstance(review_api, PublisherGitHubAPI):
        raise RuntimeError("Publisher evidence client must enforce verified publisher identity and rate-limit-only failover")
    try:
        verified_login = review_api.active_login or review_api.verify_identity()
        os.environ["OPENFOOTY_TASK_EXECUTOR_LOGIN"] = verified_login
    except Exception:
        _persist_github_cooldown_state(cooldown_store, governor)
        raise
    try:
        snapshot = store.load().snapshot
    except Exception as exc:  # noqa: BLE001 - report only fixed API failure class
        state_status = _persist_github_cooldown_state(cooldown_store, governor)
        return [{
            "status": "blocked",
            "reason": f"ledger_read_{type(exc).__name__}",
            "cooldown_state": state_status,
        }]
    try:
        intake = _register_external_review_candidates(store, review_api, policy_path)
        snapshot = store.load().snapshot
    except Exception as exc:  # noqa: BLE001 - persist cooldowns after intake/read failures
        state_status = _persist_github_cooldown_state(cooldown_store, governor)
        return [{
            "status": "blocked",
            "reason": f"reconciliation_intake_{type(exc).__name__}",
            "cooldown_state": state_status,
        }]
    eligible_intake_statuses = {
        "registered_for_independent_review", "already_registered",
    }
    eligible_open_prs = {
        (item.get("repository"), item.get("pull_request"))
        for item in intake
        if item.get("status") in eligible_intake_statuses
        and isinstance(item.get("repository"), str)
        and isinstance(item.get("pull_request"), int)
        and not isinstance(item.get("pull_request"), bool)
    }
    try:
        snapshot, candidates = load_review_queue_with_retry(store, eligible_open_prs)
    except Exception as exc:  # noqa: BLE001 - keep ledger failures fail-closed
        decisions = [{"review_intake": item} for item in intake]
        decisions.append({"status": "blocked", "reason": f"review_queue_read_{type(exc).__name__}"})
        _persist_github_cooldown_state(cooldown_store, governor)
        return decisions
    decisions: list[dict[str, Any]] = [{"review_intake": item} for item in intake]
    decisions.append({
        "status": "review_queue_scan",
        "eligible_open_pr_count": len(eligible_open_prs),
        "ledger_candidate_count": len(candidates),
        "review_only": not allow_merge,
    })
    if eligible_open_prs and not candidates:
        # The invariant exists to catch a registration write that never landed.
        # A record that exists but is not actionable this cycle is a different
        # state: a block that clears itself when the head moves needs no
        # operator, and failing the whole run for it painted every scheduled
        # reconciliation red while nothing was wrong. A block that needs the
        # repair lane still fails, because that red run is its only signal.
        self_clearing = _self_clearing_block_pull_requests(snapshot.tasks)
        unexplained = eligible_open_prs - self_clearing
        if unexplained:
            decisions.append({
                "status": "blocked",
                "reason": "review_queue_invariant_violation",
                "eligible_open_pr_count": len(eligible_open_prs),
                "ledger_candidate_count": 0,
            })
    api = GitHubAPI(target_token or review_token, governor=governor, identity_label="merge")
    auditor_api = GitHubAPI(auditor_token, governor=governor, identity_label="auditor") if auditor_token.strip() else None
    expected_auditor = os.environ.get("OPENFOOTY_EXPECTED_AUDITOR_LOGIN", "").strip()
    publisher_logins = tuple(filter(None, (
        os.environ.get("OPENFOOTY_TASK_EXECUTOR_LOGIN", "").strip(),
        "jacksonader003-ship-it",
        "Cyber-Ghorst",
    )))
    produced_criteria = _produced_task_criteria(snapshot)

    def reconcile(task):
        return _reconcile_review_candidate(
            task, allow_merge=allow_merge, api=api, review_api=review_api,
            auditor_api=auditor_api, expected_auditor=expected_auditor,
            publisher_logins=publisher_logins, policy_path=policy_path,
            ledger_token=ledger_token, max_parallel_reviews=max_parallel_reviews,
            produced_criteria=produced_criteria,
        )

    # Each independent review is a separate model call against a separate
    # pull request, so a review-only run may audit a small batch at once.
    # Merge reconciliation stays strictly sequential: two merges in flight
    # would race on the same base branch.
    bound = max_parallel_audits if not allow_merge else 1
    for batch, stop in _map_bounded(reconcile, candidates, bound):
        decisions.extend(batch)
        if stop:
            break
    decisions.append({
        "status": "github_cooldown_state",
        "load": cooldown_state_load,
        "persist": _persist_github_cooldown_state(cooldown_store, governor),
    })
    decisions.append({"status": "github_request_governor", "metrics": governor.snapshot()})
    return decisions


def _write_cost_report_if_requested(run_summary: dict[str, Any]) -> None:
    path = os.environ.get("OPENFOOTY_COST_REPORT_PATH", "").strip()
    if not path:
        return
    try:
        from openfooty_agents.providers.cost_report import write_cost_report
        write_cost_report(path, run_summary=run_summary)
    except Exception:  # noqa: BLE001 - reporting must not fail the cycle
        pass


def main(argv: list[str] | None = None) -> int:
    # Provider diagnostics contain only fixed, non-content metadata. Enable INFO
    # output in the controlled CLI so those diagnostics reach workflow logs.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments in (["--reconcile-merges-only"], ["--review-open-prs-only"]):
        review_only = arguments == ["--review-open-prs-only"]
        ledger_token = os.environ.get("GITHUB_TOKEN", "").strip()
        merge_token = os.environ.get("OPENFOOTY_MERGE_TOKEN", "").strip()
        auditor_token = os.environ.get("OPENFOOTY_AUDITOR_TOKEN", "").strip()
        publisher_token = os.environ.get("TARGET_REPOSITORY_PUBLISHER_TOKEN", "").strip()
        secondary_publisher_token = os.environ.get("CYBER_GHORST_PUBLISHER_TOKEN", "").strip()
        if not ledger_token or (not review_only and not merge_token) or not publisher_token:
            print(json.dumps({"ok": False, "error": "central_ledger_and_publisher_credentials_required" if review_only else "central_ledger_merge_and_publisher_credentials_required"}))
            return 2
        configured = [ledger_token, publisher_token]
        if merge_token and not review_only:
            configured.append(merge_token)
        if secondary_publisher_token:
            configured.append(secondary_publisher_token)
        if auditor_token:
            configured.append(auditor_token)
        if len(configured) != len(set(configured)):
            print(json.dumps({"ok": False, "error": "ledger_merge_publisher_and_optional_auditor_credentials_must_be_distinct"}))
            return 2
        try:
            configured_login = os.environ.get("OPENFOOTY_TASK_EXECUTOR_LOGIN", "").strip()
            allowed_publisher_logins = {
                (os.environ.get("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN", "").strip() or "jacksonader003-ship-it").casefold(),
                (os.environ.get("OPENFOOTY_EXPECTED_SECONDARY_PUBLISHER_LOGIN", "").strip() or "Cyber-Ghorst").casefold(),
            }
            if configured_login and configured_login.casefold() not in allowed_publisher_logins:
                print(json.dumps({"ok": False, "error": "configured_executor_login_is_not_an_allowlisted_publisher"}))
                return 2
            publisher_api = None
            store = GitHubContentsLedgerStore(token=ledger_token)
            # Order reviews first, straight from the open pull requests. A PR
            # whose checks are queued, failing, or whose base moved still
            # deserves a review of its exact head; the merge gate keeps the
            # green-check requirement on its own.
            review_orders: list[dict[str, Any]] = []
            review_criteria: dict[tuple[str, int], tuple[str, ...]] = {}
            if review_only and auditor_token:
                try:
                    review_criteria = _produced_task_criteria(store.load().snapshot)
                except Exception:  # noqa: BLE001 - an unreadable ledger offers no criteria
                    review_criteria = {}
                review_orders = _order_open_pull_request_reviews(
                    GitHubAPI(publisher_token), GitHubAPI(auditor_token),
                    Path(__file__).resolve().parents[2] / "config" / "merge_policy.json",
                    expected_auditor_login=(
                        os.environ.get("OPENFOOTY_EXPECTED_AUDITOR_LOGIN", "").strip()
                        or "CyGhJa002"
                    ),
                    executor_login=configured_login,
                    publisher_logins=tuple(sorted(allowed_publisher_logins)),
                    max_parallel_reviews=_policy_bound("max_parallel_reviews"),
                    criteria_by_pull_request=review_criteria,
                )
            decisions = _run_guarded_merge_reconciliation(
                store, ledger_token=ledger_token, target_token=merge_token or publisher_token,
                auditor_token=auditor_token, review_token=publisher_token,
                secondary_review_token=secondary_publisher_token, publisher_api=publisher_api,
                policy_path=Path(__file__).resolve().parents[2] / "config" / "merge_policy.json",
                allow_merge=not review_only,
                max_parallel_audits=_policy_bound("max_parallel_audits"),
                max_parallel_reviews=_policy_bound("max_parallel_reviews"),
            )
            # A review-only run cannot execute repairs. Repair-side states are
            # the repair lane's business; failing on them turned every pending
            # repair anywhere into a red check on unrelated pull requests.
            failing_states = {
                "registration_blocked", "repository_intake_blocked",
            }
            if not review_only:
                failing_states = failing_states | {
                    "blocked", "changes_requested_waiting_for_repair",
                }
            reconciliation_failed = any(
                item.get("status") in failing_states
                or (
                    isinstance(item.get("review_intake"), dict)
                    and item["review_intake"].get("status") in {
                        "registration_blocked", "repository_intake_blocked",
                    }
                )
                for item in decisions
            )
            # An open, reviewable PR with no review ordered is a failure, not a
            # quiet skip: it is the one state in which nothing will ever review
            # that head. An approval with an empty body is a failure too, because
            # a checkmark that states nothing is not evidence.
            review_order_failures = [
                item for item in review_orders
                if item.get("status") in REVIEW_ORDER_FAILURE_STATUSES
            ]
            counts: dict[str, int] = {}
            for item in review_orders:
                counts[item["status"]] = counts.get(item["status"], 0) + 1
            failed = reconciliation_failed or bool(review_order_failures)
            print(json.dumps({
                "ok": not failed,
                "mode": "open_pr_review_only" if review_only else "merge_reconciliation_only",
                "executor_identity_verified": True,
                "merge_decisions": decisions,
                "review_orders": review_orders,
                "review_order_counts": counts,
                "review_order_failures": [item["status"] for item in review_order_failures],
            }, sort_keys=True))
            return 1 if failed else 0
        except Exception as exc:  # noqa: BLE001 - emit only a fixed diagnostic
            print(json.dumps({
                "ok": False,
                "error": "merge_reconciliation_failed_" + _safe_merge_reconciliation_error(exc),
            }))
            return 1
    if arguments == ["--reconcile-reviews-only"]:
        ledger_token = os.environ.get("GITHUB_TOKEN", "").strip()
        read_token = os.environ.get("TARGET_REPOSITORY_READ_TOKEN", "").strip()
        policy_raw = os.environ.get("OPENFOOTY_RUNTIME_POLICY_JSON", "").strip()
        if not ledger_token or not read_token or not policy_raw:
            print(json.dumps({"ok": False, "error": "ledger_read_and_runtime_policy_required"}))
            return 2
        if ledger_token == read_token:
            print(json.dumps({"ok": False, "error": "ledger_and_read_credentials_must_be_distinct"}))
            return 2
        try:
            policy = load_runtime_policy(policy_raw)
            # Review-only repositories are deliberately separate from execution
            # profiles. Their evidence can settle existing review ledger records,
            # but they cannot be dispatched or included in repair execution.
            repositories = tuple(sorted(set(policy["repositories"]) | REVIEW_ONLY_REPOSITORIES))
            store = GitHubContentsLedgerStore(token=ledger_token)
            # Intake and reconciliation read the same pull requests, so they
            # share one governor: the second read is a cache hit and every read
            # counts against the same cycle budget.
            governor = GitHubRequestGovernor()
            review_api = GitHubAPI(read_token, governor=governor, identity_label="merge")
            policy_path = Path(__file__).resolve().parents[2] / "config" / "merge_policy.json"
            evidence_reader = GitHubCompletionEvidenceReader(
                read_token, governor=governor, identity_label="merge",
            )
            intake, result = _review_reconciliation_pass(
                store, review_api, evidence_reader, policy_path, repositories,
            )
            print(json.dumps({
                "ok": True, "mode": "auditor_review_reconciliation_only",
                "intake": intake,
                "repositories_scanned": list(repositories),
                "records_deferred": result is None,
                "completed": [] if result is None else list(result.completed_task_ids),
                "pending": [] if result is None else list(result.pending_task_ids),
                "blocked": [] if result is None else list(result.blocked_task_ids),
                "repair_tasks_queued": [] if result is None else list(result.repair_task_ids),
                "provider_calls_made": False,
                "task_execution_started": False,
                "github_request_governor": governor.snapshot(),
            }, sort_keys=True))
            return 0
        except Exception as exc:  # noqa: BLE001 - emit only safe exception class
            print(json.dumps({"ok": False, "error": f"review_reconciliation_failed_{type(exc).__name__}"}))
            return 1
    if arguments == ["--reconcile-sandbox-reviews-only"]:
        ledger_token = os.environ.get("GITHUB_TOKEN", "").strip()
        read_token = os.environ.get("TARGET_REPOSITORY_READ_TOKEN", "").strip()
        policy_raw = os.environ.get("OPENFOOTY_RUNTIME_POLICY_JSON", "").strip()
        if not policy_raw:
            policy_path = Path(__file__).resolve().parents[2] / "config" / "runtime_policy.json"
            try:
                policy_raw = policy_path.read_text(encoding="utf-8")
            except OSError:
                policy_raw = ""
        if not ledger_token or not read_token or not policy_raw:
            print(json.dumps({"ok": False, "error": "ledger_read_and_runtime_policy_required"}))
            return 2
        try:
            policy = load_runtime_policy(policy_raw)
            store = GitHubContentsLedgerStore(token=ledger_token)
            governor = GitHubRequestGovernor()
            evidence_reader = GitHubCompletionEvidenceReader(
                read_token, governor=governor, identity_label="merge",
            )
            result = reconcile_review_once(
                store, evidence_reader, repositories=execution_targets(policy),
            )
            print(json.dumps({
                "ok": True, "mode": "sandbox_review_reconciliation_only",
                "completed": list(result.completed_task_ids),
                "pending": list(result.pending_task_ids),
                "blocked": list(result.blocked_task_ids),
                "repair_tasks_queued": list(result.repair_task_ids),
            }, sort_keys=True))
            return 0
        except Exception as exc:  # noqa: BLE001 - emit only safe exception class
            print(json.dumps({"ok": False, "error": f"sandbox_review_reconciliation_failed_{type(exc).__name__}"}))
            return 1
    if arguments == ["--audit-ledger"]:
        token = os.environ.get("GITHUB_TOKEN", "")
        try:
            from openfooty_agents.coordinator.ledger_audit import audit_ledger

            store = GitHubContentsLedgerStore(token=token)
            snapshot = store.load().snapshot
            report = audit_ledger({"tasks": [
                {**asdict(task), "status": task.status.value}
                for task in snapshot.tasks
            ]})
            print(json.dumps(report.as_dict(), sort_keys=True))
            return 0
        except Exception as exc:  # noqa: BLE001 - emit only safe exception class
            print(json.dumps({
                "ok": False, "error": f"ledger_audit_failed_{type(exc).__name__}",
            }, sort_keys=True))
            return 1
    if arguments == ["--check-activation"]:
        try:
            from openfooty_agents.coordinator.activation import (
                activation_discrepancies, describe, load_activation,
            )

            state = load_activation(
                Path(__file__).resolve().parents[2] / "config" / "activation.json"
            )
            summary = describe(state, os.environ)
            print(json.dumps({"ok": not summary["discrepancies"], **summary}, sort_keys=True))
            return 0 if not summary["discrepancies"] else 1
        except Exception as exc:  # noqa: BLE001 - emit only safe exception class
            print(json.dumps({
                "ok": False, "error": f"activation_check_failed_{type(exc).__name__}",
            }, sort_keys=True))
            return 1
    if arguments == ["--check-queued"]:
        token = os.environ.get("GITHUB_TOKEN", "")
        try:
            targets = set(execution_targets(_load_operator_policy()))
            store = GitHubContentsLedgerStore(token=token)
            version = store.load()
            snapshot = recover_expired_claims(
                version.snapshot, datetime.now(timezone.utc),
            )
            completed = {
                task.task_id for task in snapshot.tasks
                if task.status is TaskStatus.COMPLETED
            }
            executable_tasks = tuple(
                task for task in snapshot.tasks
                if task.repository in targets
            )
            ready = select_ready_tasks(
                executable_tasks, completed_ids=completed, max_concurrent=1,
            )
            needs_executor = bool(ready)
            count = len(ready)
        except Exception as exc:  # noqa: BLE001 - emit only safe exception class
            print(json.dumps({
                "ok": False, "error": f"queue_check_failed_{type(exc).__name__}",
            }, sort_keys=True))
            return 1
        print(json.dumps({
            "ok": True, "needs_executor": needs_executor, "ready_count": count,
        }, sort_keys=True))
        output_path = os.environ.get("GITHUB_OUTPUT")
        if output_path:
            with open(output_path, "a", encoding="utf-8") as stream:
                stream.write(f"needs_executor={'true' if needs_executor else 'false'}\n")
                stream.write(f"ready_count={count}\n")
        return 0
    if arguments == ["--check-repairs-queued"]:
        token = os.environ.get("GITHUB_TOKEN", "")
        try:
            targets = set(execution_targets(_load_operator_policy()))
            store = GitHubContentsLedgerStore(token=token)
            version = store.load()
            snapshot = recover_expired_claims(version.snapshot, datetime.now(timezone.utc))
            completed = {
                task.task_id for task in snapshot.tasks
                if task.status is TaskStatus.COMPLETED
            }
            tasks_by_id = {task.task_id: task for task in snapshot.tasks}
            repair_tasks = tuple(
                task for task in snapshot.tasks
                if task.repair_of is not None
                and task.repository in targets
                and not repair_is_moot(task, tasks_by_id)
            )
            ready = select_ready_tasks(
                repair_tasks, completed_ids=completed, max_concurrent=1,
            )
            print(json.dumps({
                "ok": True, "needs_executor": bool(ready), "ready_count": len(ready),
                "repair_only": True,
            }, sort_keys=True))
            output_path = os.environ.get("GITHUB_OUTPUT")
            if output_path:
                with open(output_path, "a", encoding="utf-8") as stream:
                    stream.write(f"needs_executor={'true' if ready else 'false'}\n")
                    stream.write(f"ready_count={len(ready)}\n")
            return 0
        except Exception as exc:  # noqa: BLE001 - emit only safe exception class
            print(json.dumps({"ok": False, "error": f"repair_queue_check_failed_{type(exc).__name__}"}))
            return 1
    review_repairs_only = arguments == ["--review-repairs-only"]
    if arguments and not review_repairs_only:
        print(json.dumps({"ok": False, "error": "unsupported_arguments"}))
        return 2
    read_token = os.environ.get("TARGET_REPOSITORY_READ_TOKEN", "")
    publisher_token = os.environ.get("TARGET_REPOSITORY_PUBLISHER_TOKEN", "")
    secondary_publisher_token = os.environ.get("CYBER_GHORST_PUBLISHER_TOKEN", "").strip()
    merge_token = os.environ.get("OPENFOOTY_MERGE_TOKEN", "").strip()
    auditor_token = os.environ.get("OPENFOOTY_AUDITOR_TOKEN", "").strip()
    github_token = os.environ.get("GITHUB_TOKEN", "")
    policy_raw = os.environ.get("OPENFOOTY_RUNTIME_POLICY_JSON", "").strip()
    if not policy_raw and not review_repairs_only:
        policy_path = Path(__file__).resolve().parents[2] / "config" / "runtime_policy.json"
        try:
            policy_raw = policy_path.read_text(encoding="utf-8")
        except OSError:
            policy_raw = ""
    if review_repairs_only and not policy_raw:
        print(json.dumps({"ok": False, "error": "owner_controlled_runtime_policy_required_for_review_repair_dispatch"}))
        return 2
    image = os.environ.get("OPENFOOTY_EXECUTOR_IMAGE", "openfooty-agent-executor:runtime")
    run_id = os.environ.get("GITHUB_RUN_ID", "manual-coordinator-cycle")
    worker_id = os.environ.get("OPENFOOTY_WORKER_ID", "1").strip() or "1"
    owner = f"{run_id}-worker-{worker_id}"
    if not read_token or not github_token or not publisher_token:
        print(json.dumps({"ok": False, "error": "required_read_ledger_and_publisher_credentials_missing"}))
        return 2
    configured_credentials = [
        token for token in (
            read_token, github_token, publisher_token,
            secondary_publisher_token, merge_token, auditor_token,
        ) if token
    ]
    if len(configured_credentials) != len(set(configured_credentials)):
        print(json.dumps({"ok": False, "error": "read_ledger_publish_and_merge_credentials_must_be_distinct"}))
        return 2
    try:
        # The publisher identity must be known before audit exclusions are
        # computed. Never let a merge token stand in for the executor identity.
        _configure_publisher_identity(publisher_token, secondary_publisher_token)
        runtime_policy = load_runtime_policy(policy_raw)
        store = GitHubContentsLedgerStore(token=github_token)
        # One governor per run: review reconciliation and the guarded merge
        # gate read the same pull requests, so the second read is a cache hit
        # and every read counts against the same budget.
        cycle_governor = GitHubRequestGovernor()
        evidence_reader = GitHubCompletionEvidenceReader(
            read_token, governor=cycle_governor, identity_label="merge",
        )
        reconnaissance_reports: dict[str, Any] = {}
        patch_executor = ProductionExecutor(
            read_token=read_token, publisher_token=publisher_token,
            runtime_policy=policy_raw, image=image,
            reconnaissance_reports=reconnaissance_reports,
        )
        executor = RoleDispatchingExecutor(
            patch_executor,
            CompletionInvestigationExecutor(
                output_dir=os.environ.get("OPENFOOTY_COMPLETION_OUTPUT", "completion-run"),
            ),
        )
        reconnaissance = _reconnaissance_scanner(
            store=store, read_token=read_token,
            reconnaissance_reports=reconnaissance_reports,
        )
        cycles = []
        for cycle_number in range(1, 6):
            result = run_cycle(
                store, executor, evidence_reader, reconnaissance,
                owner=owner, now=datetime.now(timezone.utc),
                lease_seconds=1800, heartbeat_interval_seconds=300,
                repair_only=review_repairs_only,
                review_repositories=tuple(sorted(runtime_policy["repositories"])),
                execution_repositories=execution_targets(runtime_policy),
                max_tasks_per_cycle=runtime_policy.get("max_dispatch_per_cycle", 1),
            )
            # Repair-only cycles must not intake, audit, or merge unrelated PRs.
            # Normal merge reconciliation remains in the standard coordinator cycle.
            merge_decisions = [] if review_repairs_only else _run_guarded_merge_reconciliation(
                store, ledger_token=github_token, target_token=merge_token,
                auditor_token=auditor_token, review_token=publisher_token,
                secondary_review_token=secondary_publisher_token,
                policy_path=Path(__file__).resolve().parents[2] / "config" / "merge_policy.json",
                governor=cycle_governor,
            )
            cycles.append({
                "cycle": cycle_number,
                "merge_decisions": merge_decisions,
                "review_completed": list(result.review.completed_task_ids),
                "review_pending": list(result.review.pending_task_ids),
                "review_blocked": list(result.review.blocked_task_ids),
                "review_failed": list(getattr(result.review, "failed_task_ids", ())),
                "repair_tasks_queued": list(result.review.repair_task_ids),
                "reconnaissance_task": result.reconnaissance.task_id,
                "dispatch_status": result.dispatch.status,
                "dispatch_task": result.dispatch.task_id,
                "dispatch_rounds": [
                    {
                        "reconnaissance_task": reconnaissance.task_id,
                        "dispatch_status": dispatch.status,
                        "dispatch_task": dispatch.task_id,
                    }
                    for reconnaissance, dispatch in result.rounds
                ],
                "detail": result.dispatch.detail[:300],
            })
            if result.dispatch.status == "lease_lost":
                raise RuntimeError("task_lease_lost")
            if result.dispatch.status == "ledger_conflict":
                continue
            if result.dispatch.status == "idle" and result.reconnaissance.task_id is not None:
                # Another worker may have claimed the scanned task while this
                # worker was scanning; continue so we can scan the next ready task.
                continue
            if result.dispatch.status == "idle" or result.dispatch.task_id is None:
                break
    except Exception as exc:  # noqa: BLE001 - emit only safe exception class
        payload = {"ok": False, "error": f"coordinator_cycle_failed_{type(exc).__name__}"}
        if isinstance(exc, RuntimeConfigurationError):
            payload["reason"] = _safe_runtime_configuration_reason(exc)
        print(json.dumps(payload, sort_keys=True))
        return 1
    attempted_task_ids = list(dict.fromkeys(
        round_item["dispatch_task"]
        for item in cycles for round_item in item.get("dispatch_rounds", ())
        if round_item["dispatch_task"]
    ))
    reviewed_task_ids = list(dict.fromkeys(
        task_id for item in cycles
        for task_id in item["review_completed"] + item["review_pending"]
    ))
    try:
        final_snapshot = store.load().snapshot
        task_outcome = _summarize_coordinator_outcome(final_snapshot, cycles, attempted_task_ids)
    except Exception as exc:  # noqa: BLE001 - report only the safe exception class
        print(json.dumps({
            "ok": False, "task_outcome": "ledger_read_failed",
            "error": f"final_ledger_read_failed_{type(exc).__name__}",
            "cycles_run": len(cycles), "cycles": cycles,
            "tasks_published_or_attempted": attempted_task_ids,
        }, sort_keys=True))
        return 1

    try:
        outcome_reports = _report_completed_task_outcomes(
            GitHubAPI(github_token, governor=cycle_governor, identity_label="ledger"),
            final_snapshot, os.environ.get("GITHUB_REPOSITORY", ""),
        )
    except Exception as exc:  # noqa: BLE001 - reporting is not part of the cycle's contract
        outcome_reports = [{"status": "report_failed", "reason": type(exc).__name__}]

    successful_cycle = task_outcome in {"idle", "awaiting_review", "completed"}
    _write_cost_report_if_requested({
        "task_outcome": task_outcome,
        "cycles_run": len(cycles),
        "tasks_published_or_attempted": attempted_task_ids,
        "tasks_reconciled": reviewed_task_ids,
    })
    print(json.dumps({
        "ok": successful_cycle,
        "orchestration_completed": True,
        "task_outcome": task_outcome,
        "task_completed": task_outcome == "completed",
        "cycles_run": len(cycles),
        "cycles": cycles,
        "tasks_published_or_attempted": attempted_task_ids,
        "tasks_reconciled": reviewed_task_ids,
        "task_outcome_reports": outcome_reports,
    }, sort_keys=True))
    return 0 if successful_cycle else 1


if __name__ == "__main__":
    raise SystemExit(main())
