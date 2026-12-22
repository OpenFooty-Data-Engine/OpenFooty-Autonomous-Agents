"""Live GitHub evidence, durable PR audit, and guarded merge execution."""
from __future__ import annotations
import argparse
import fnmatch
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
import re
import sys
import urllib.error
import threading
import urllib.request
from pathlib import Path
from urllib.parse import quote
from openfooty_agents.coordinator.github_checks import latest_gating_checks
from openfooty_agents.coordinator.merge_gate import (
    MergeCheck, MergeEvidence, MergePolicy, MergeReview, MergeThread,
    evaluate_merge, repository_matches_allowlist, serialize_merge_audit,
)
from openfooty_agents.coordinator.review import REVIEW_ROLE, decode_review_checkpoint
from openfooty_agents.coordinator.scheduler import TaskStatus
from openfooty_agents.coordinator.github_request_governor import GitHubRequestGovernor, persist_cooldown_state, restore_cooldowns
from openfooty_agents.integrations.github_ledger import GitHubContentsLedgerStore

API = "https://api.github.com"
GRAPHQL = "https://api.github.com/graphql"

# GitHub paginates every list endpoint. A malformed or malicious Link header or
# cursor can otherwise keep a cycle alive forever; bound both the cycle and the
# total page count.
MAX_PAGINATION_PAGES = 1000

class GitHubAPI:
    def __init__(
        self, token: str, opener=urllib.request.urlopen, *,
        governor: GitHubRequestGovernor | None = None,
        identity_label: str = "default",
    ):
        if not token: raise ValueError("GITHUB_TOKEN is required")
        if not isinstance(identity_label, str) or not identity_label.strip():
            raise ValueError("A non-empty GitHub API identity label is required")
        self.token, self.opener = token, opener
        self.governor = governor or GitHubRequestGovernor()
        self.identity_label = identity_label.strip()
    def request(self, method: str, url: str, payload: dict | None = None, *, fresh: bool = False):
        method = method.upper()
        cacheable = method == "GET"
        if cacheable:
            found, cached = self.governor.lookup(self.identity_label, url, fresh=fresh)
            if found:
                return cached
        else:
            # Any attempted mutation invalidates cycle-local read state. This is
            # deliberately conservative when GitHub's outcome is ambiguous.
            self.governor.invalidate()
        self.governor.reserve(self.identity_label)
        body = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(url, data=body, method=method, headers={
            "Accept": "application/vnd.github+json", "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json",
            "User-Agent": "OpenFooty-Safe-Merge-Gate"})
        try:
            with self.opener(req, timeout=30) as response:
                raw = response.read()
                result = (json.loads(raw.decode()) if raw else None), response.headers
                self.governor.observe_headers(self.identity_label, response.headers)
                if cacheable:
                    self.governor.store(self.identity_label, url, result[0], response.headers)
                return result
        except urllib.error.HTTPError as exc:
            # Keep diagnostics useful without ever recording response bodies wholesale.
            # GitHub's error message and accepted-permission header distinguish
            # token scope, org/SSO policy, IP allowlists, and rate limits.
            try:
                error_payload = json.loads(exc.read().decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                error_payload = {}
            message = str(error_payload.get("message", "")).casefold()
            headers = exc.headers or {}
            self.governor.observe_headers(self.identity_label, headers)
            accepted = headers.get("X-Accepted-GitHub-Permissions", "")
            accepted = "".join(ch for ch in accepted if ch.isalnum() or ch in "_=,; -")[:160]
            if "resource not accessible" in message:
                reason = "resource_not_accessible"
            elif "saml" in message or headers.get("X-GitHub-SSO"):
                reason = "sso_authorization_required"
            elif "ip address" in message and ("allow" in message or "block" in message):
                reason = "ip_allowlist_blocked"
            elif (
                exc.code == 429 or "rate limit" in message
                or str(headers.get("X-RateLimit-Remaining", "")).strip() == "0"
            ):
                reason = "rate_limited"
            elif "outside collaborator" in message or "collaborator" in message:
                reason = "collaborator_access_restriction"
            elif exc.code == 403:
                reason = "forbidden"
            else:
                reason = "http_error"
            detail = f"github_api_http_{exc.code}_{reason}"
            if reason == "rate_limited":
                delay = self.governor.record_rate_limit(self.identity_label, headers)
                detail += f";retry_after_seconds={int(delay)}"
            if accepted:
                detail += f";accepted_permissions={accepted}"
            request_id = str(headers.get("X-GitHub-Request-Id", ""))
            request_id = re.sub(r"[^A-Za-z0-9:_-]", "", request_id)[:80]
            if request_id:
                detail += f";github_request_id={request_id}"
            if headers.get("X-GitHub-SSO"):
                detail += ";github_sso_header_present"
            remaining = str(headers.get("X-RateLimit-Remaining", "")).strip()
            if headers.get("Retry-After"):
                detail += ";retry_after_present"
            if remaining:
                detail += f";rate_limit_remaining={remaining[:16]}"
            reset = str(headers.get("X-RateLimit-Reset", "")).strip()
            if reset.isdigit():
                detail += f";rate_limit_reset={reset}"
            raise RuntimeError(detail) from None
        except (urllib.error.URLError, TimeoutError):
            raise RuntimeError("github_api_transport_error") from None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise RuntimeError("github_api_invalid_json") from None
    def get(self, path: str, *, fresh: bool = False):
        return self.request("GET", API + path, fresh=fresh)[0]
    def pages(self, path: str, *, fresh: bool = False) -> list[dict]:
        rows, url = [], API + path
        seen: set[str] = set()
        while url:
            if url in seen:
                raise RuntimeError("github_api_pagination_loop")
            if len(seen) >= MAX_PAGINATION_PAGES:
                raise RuntimeError("github_api_pagination_limit")
            seen.add(url)
            page, headers = self.request("GET", url, fresh=fresh)
            if not isinstance(page, list): raise RuntimeError("github_api_expected_list")
            rows.extend(page)
            url = ""
            for part in headers.get("Link", "").split(","):
                if 'rel="next"' in part:
                    url = part[part.find("<") + 1:part.find(">")]
                    break
        return rows
    def graphql(self, query: str, variables: dict) -> dict:
        data = self.request("POST", GRAPHQL, {"query": query, "variables": variables})[0]
        if data.get("errors"): raise RuntimeError("github_graphql_error")
        return data["data"]


class PublisherGitHubAPI(GitHubAPI):
    """Publisher API with identity-pinned, one-way rate-limit failover.

    Only explicit GitHub rate-limit responses can activate the secondary
    credential. Permission, SSO, identity, and transport failures do not.
    The dedicated merge credential must not use this class.
    """

    def __init__(
        self,
        primary_token: str,
        secondary_token: str = "",
        opener=urllib.request.urlopen,
        *,
        expected_primary_login: str = "jacksonader003-ship-it",
        expected_secondary_login: str = "Cyber-Ghorst",
        governor: GitHubRequestGovernor | None = None,
    ):
        super().__init__(
            primary_token, opener=opener, governor=governor,
            identity_label=expected_primary_login,
        )
        if secondary_token and secondary_token == primary_token:
            raise ValueError("Publisher credentials must be distinct")
        self.secondary_token = secondary_token.strip()
        self.expected_primary_login = expected_primary_login
        self.expected_secondary_login = expected_secondary_login
        self.active_login = ""
        self.fallback_used = False
        # Parallel audit threads share this client; failover must happen once.
        self._failover_lock = threading.Lock()

    @staticmethod
    def _is_rate_limit_error(error: RuntimeError) -> bool:
        message = str(error)
        return "_rate_limited" in message or message.startswith("github_api_http_429_")

    def _activate_secondary(self) -> None:
        if self.fallback_used or not self.secondary_token:
            raise RuntimeError("publisher_rate_limit_fallback_unavailable")
        backup = GitHubAPI(
            self.secondary_token, opener=self.opener, governor=self.governor,
            identity_label=self.expected_secondary_login,
        )
        profile = backup.get("/user", fresh=True)
        login = profile.get("login", "") if isinstance(profile, dict) else ""
        if not isinstance(login, str) or login.casefold() != self.expected_secondary_login.casefold():
            raise RuntimeError("publisher_fallback_identity_mismatch")
        self.governor.record_fallback(self.identity_label, login)
        self.token = self.secondary_token
        self.identity_label = login
        self.active_login = login
        os.environ["OPENFOOTY_TASK_EXECUTOR_LOGIN"] = login
        self.fallback_used = True

    def request(self, method: str, url: str, payload: dict | None = None, *, fresh: bool = False):
        try:
            return super().request(method, url, payload, fresh=fresh)
        except RuntimeError as exc:
            if not self._is_rate_limit_error(exc) or not self.secondary_token:
                raise
            with self._failover_lock:
                if not self.fallback_used:
                    self._activate_secondary()
            return super().request(method, url, payload, fresh=fresh)

    def verify_identity(self) -> str:
        profile = self.get("/user", fresh=True)
        login = profile.get("login", "") if isinstance(profile, dict) else ""
        expected = self.expected_secondary_login if self.fallback_used else self.expected_primary_login
        if not isinstance(login, str) or login.casefold() != expected.casefold():
            raise RuntimeError("publisher_identity_mismatch")
        self.active_login = login
        return login


def load_policy(path: str, repository: str) -> MergePolicy:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    allowed = tuple(raw.get("allowed_repositories", []))
    if not repository_matches_allowlist(repository, allowed):
        raise ValueError(f"Repository is not allowlisted: {repository}")
    checks_by_repository = raw.get("required_checks_by_repository", {})
    required = checks_by_repository.get(repository)
    if required is None:
        owner = repository.partition("/")[0]
        for pattern in (f"{owner}/*", "*"):
            if pattern in checks_by_repository:
                required = checks_by_repository[pattern]
                break
    if not required: raise ValueError(f"No required checks configured for {repository}")
    if raw.get("enabled") is True or raw.get("dry_run") is False:
        for key in ("auditor_logins", "owner_logins"):
            if any(not v or v.startswith("REPLACE_") for v in raw.get(key, [])):
                raise ValueError(f"Replace placeholder identities in {key} before enabling execution")
    return MergePolicy(
        version=str(raw["version"]), enabled=raw.get("enabled") is True,
        dry_run=raw.get("dry_run") is not False,
        allowed_repositories=allowed,
        allowed_base_branches=tuple(raw.get("allowed_base_branches", [])),
        required_checks=tuple(required), auditor_logins=tuple(raw.get("auditor_logins", [])),
        owner_logins=tuple(raw.get("owner_logins", [])),
        high_risk_paths=tuple(raw.get("high_risk_paths", [])),
        high_risk_prefixes=tuple(raw.get("high_risk_prefixes", [])),
        merge_method=raw.get("merge_method", "squash"),
        max_queued_check_wait_minutes=_queued_check_wait_minutes(raw))

def _queued_check_wait_minutes(raw: dict) -> int:
    value = raw.get("max_queued_check_wait_minutes", 45)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("max_queued_check_wait_minutes must be a non-negative integer")
    return value


def _review_threads(reader, query: str, variables: dict) -> list[MergeThread]:
    """Read every review-thread page, refusing a repeated or endless cursor."""
    threads: list[MergeThread] = []
    cursor = None
    seen_cursors: set[str] = set()
    for _ in range(MAX_PAGINATION_PAGES):
        data = reader.graphql(query, {**variables, "cursor": cursor})
        connection = data["repository"]["pullRequest"]["reviewThreads"]
        threads.extend(
            MergeThread(item["id"], bool(item["isResolved"]))
            for item in connection["nodes"]
        )
        page = connection["pageInfo"]
        if not page["hasNextPage"]:
            return threads
        next_cursor = page.get("endCursor")
        if not next_cursor or next_cursor in seen_cursors:
            raise RuntimeError("github_graphql_pagination_loop")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    raise RuntimeError("github_graphql_pagination_limit")


def collect_evidence(api: GitHubAPI, repository: str, number: int, policy: MergePolicy, ledger_token: str | None = None, evidence_api: GitHubAPI | None = None, *, fresh: bool = False) -> MergeEvidence:
    # A fresh pass is used immediately before merging. Clear any same-cycle
    # reads before collecting the complete evidence set again.
    reader = evidence_api or api
    if fresh and getattr(reader, "governor", None) is not None:
        reader.governor.invalidate()
    # Read PR/check/review evidence with the publisher credential; reserve the
    # dedicated merge credential for the final merge request only.
    owner, name = repository.split("/", 1)
    prefix = f"/repos/{owner}/{name}"
    ledger_governor = getattr(api, "governor", None) or GitHubRequestGovernor()
    ledger = GitHubContentsLedgerStore(
        token=ledger_token or api.token, governor=ledger_governor,
        identity_label="ledger",
    ).load().snapshot
    checkpoints = []
    review_checkpoints = []
    for task in ledger.tasks:
        if task.status not in (TaskStatus.AWAITING_REVIEW, TaskStatus.COMPLETED) or not task.checkpoint:
            continue
        try:
            candidate = decode_review_checkpoint(task.checkpoint)
        except ValueError:
            continue
        if candidate.repository == repository and candidate.pull_request == number:
            checkpoints.append(candidate)
            if getattr(task, "role", "") == REVIEW_ROLE:
                review_checkpoints.append(candidate)
    # The published engineering task keeps the PR checkpoint too, so prefer the
    # evidence-review record and treat the engineering copy as a fallback.
    selected = review_checkpoints or checkpoints
    if len(selected) != 1:
        raise RuntimeError("A unique awaiting-review task-ledger checkpoint is required")
    checkpoint = selected[0]
    pr = reader.get(f"{prefix}/pulls/{number}")
    head, base = pr["head"]["sha"], pr["base"]["sha"]
    base_branch = pr["base"]["ref"]
    live_base = reader.get(f"{prefix}/branches/{quote(base_branch, safe='')}")
    live_base_sha = (live_base.get("commit") or {}).get("sha", "") if isinstance(live_base, dict) else ""
    tree = reader.get(f"{prefix}/commits/{head}")["commit"]["tree"]["sha"]
    check_data = reader.get(f"{prefix}/commits/{head}/check-runs?per_page=100")
    raw_checks = check_data.get("check_runs", [])
    latest_checks = latest_gating_checks(reader, prefix, raw_checks)
    checks = tuple(MergeCheck(item.get("name", ""), item.get("head_sha", ""),
                              item.get("status", ""), item.get("conclusion") or "",
                              item.get("completed_at") or "", item.get("started_at") or "")
                   for item in latest_checks.values())
    queued_check_timeouts = _queued_check_timeouts(checks, policy)
    check_inventory_complete = (
        isinstance(raw_checks, list)
        and isinstance(check_data.get("total_count"), int)
        and check_data.get("total_count") == len(raw_checks)
    )
    runs = reader.get(f"{prefix}/actions/runs?head_sha={head}&event=pull_request&per_page=100")
    matching_base = any(run.get("head_sha") == head and
        any(item.get("base", {}).get("sha") == base for item in run.get("pull_requests", []))
        for run in runs.get("workflow_runs", []))
    tested_base = base if matching_base else ""
    raw_reviews = reader.pages(f"{prefix}/pulls/{number}/reviews?per_page=100")
    reviews = tuple(MergeReview(
        login=(item.get("user") or {}).get("login", ""),
        state=(item.get("state") or "").upper(), commit_sha=item.get("commit_id", ""),
        submitted_at=item.get("submitted_at") or "",
        identity_role=("owner" if (item.get("user") or {}).get("login") in policy.owner_logins else "auditor"))
        for item in raw_reviews)
    query = """
    query($owner:String!, $name:String!, $number:Int!, $cursor:String) {
      repository(owner:$owner, name:$name) {
        pullRequest(number:$number) {
          reviewThreads(first:100, after:$cursor) {
            nodes { id isResolved }
            pageInfo { hasNextPage endCursor }
          }
        }
      }
    }"""
    threads = _review_threads(
        reader, query, {"owner": owner, "name": name, "number": number},
    )
    files = reader.pages(f"{prefix}/pulls/{number}/files?per_page=100")
    return MergeEvidence(
        repository=repository, pull_request=number, state=pr.get("state", ""),
        is_draft=bool(pr.get("draft")), merged=bool(pr.get("merged")),
        base_branch=pr["base"]["ref"], author_login=(pr.get("user") or {}).get("login", ""),
        task_executor_login=os.environ.get("OPENFOOTY_TASK_EXECUTOR_LOGIN", ""),
        head_sha=head, base_sha=base,
        tested_base_sha=(checkpoint.tested_base_sha if matching_base and checkpoint.tested_base_sha == base else ""),
        tested_tree_sha=checkpoint.tested_tree_sha, published_tree_sha=tree,
        checkpoint_repository=checkpoint.repository,
        checkpoint_pull_request=checkpoint.pull_request,
        checkpoint_base_sha=checkpoint.tested_base_sha,
        checkpoint_tree_sha=checkpoint.tested_tree_sha,
        checkpoint_required_checks=checkpoint.required_checks,
        checkpoint_auditor_logins=checkpoint.auditor_logins,
        checkpoint_owner_signoff_required=checkpoint.owner_signoff_required,
        checkpoint_owner_logins=checkpoint.owner_logins,
        changed_paths=tuple(item["filename"] for item in files),
        checks=checks, reviews=reviews, threads=tuple(threads),
        check_inventory_complete=check_inventory_complete,
        live_base_sha=live_base_sha, queued_check_timeouts=queued_check_timeouts)

def _queued_check_timeouts(checks: tuple[MergeCheck, ...], policy: MergePolicy) -> tuple[str, ...]:
    """Name queued, non-required checks that never started within the policy wait.

    A required check is never tolerated, and neither is one that reports a
    conclusion: the gate drops missing evidence, not bad evidence. A queued
    check without a start timestamp counts as never started.
    """
    limit = policy.max_queued_check_wait_minutes
    if not isinstance(limit, int) or limit <= 0:
        return ()
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=limit)
    required = set(policy.required_checks)
    stalled = []
    for check in checks:
        if check.status != "queued" or check.conclusion or check.completed_at:
            continue
        if not check.name or check.name in required:
            continue
        started = _parse_timestamp(check.started_at)
        # A queued check with no start timestamp has never started, which is the
        # case this tolerance exists for.
        if started is None or started <= cutoff:
            stalled.append(check.name)
    return tuple(sorted(stalled))


def _parse_timestamp(value: str):
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def persist_audit(api: GitHubAPI, repository: str, number: int, audit_json: str) -> None:
    audit = json.loads(audit_json)
    marker = f"openfooty-merge-audit:{audit['decision']['audit_id']}"
    owner, name = repository.split("/", 1)
    comments = api.pages(f"/repos/{owner}/{name}/issues/{number}/comments?per_page=100")
    if any(marker in (item.get("body") or "") for item in comments): return
    body = "<!-- " + marker + " -->\n### OpenFooty merge-gate audit\n\nJSON record:\n\n" + json.dumps(audit, sort_keys=True, indent=2) + "\n\nAppend-only; no credentials or secret values are recorded."
    api.request("POST", f"{API}/repos/{owner}/{name}/issues/{number}/comments", {"body": body})

def request_auditor_review(api: GitHubAPI, repository: str, number: int, policy: MergePolicy) -> tuple[str, ...]:
    """Request exact independent reviewers automatically; never approve on their behalf."""
    owner, name = repository.split("/", 1)
    prefix = f"/repos/{owner}/{name}"
    pr = api.get(f"{prefix}/pulls/{number}")
    author = (pr.get("user") or {}).get("login", "")
    executor = os.environ.get("OPENFOOTY_TASK_EXECUTOR_LOGIN", "").strip()
    excluded = {author.casefold(), executor.casefold()}
    eligible = tuple(login for login in policy.auditor_logins
                     if login.casefold() not in excluded)
    if not eligible:
        raise RuntimeError("No independent trusted auditor is eligible to review this PR")
    already = {item.get("login", "").casefold()
               for item in (pr.get("requested_reviewers") or []) if isinstance(item, dict)}
    head_sha = (pr.get("head") or {}).get("sha", "")
    reviews = api.pages(f"{prefix}/pulls/{number}/reviews?per_page=100")
    reviewed_on_head = {
        (item.get("user") or {}).get("login", "").casefold()
        for item in reviews
        if item.get("commit_id") == head_sha
        and item.get("state") in {"APPROVED", "CHANGES_REQUESTED"}
    }
    # Bot reviewers cannot be requested through this endpoint; the installed
    # Auditor App reviews independently. Only request the human backup when its
    # dedicated automation token is configured, otherwise never create a manual gate.
    backup_enabled = bool(os.environ.get("OPENFOOTY_AUDITOR_TOKEN", "").strip())
    missing = tuple(login for login in eligible
                    if backup_enabled
                    and not login.casefold().endswith("[bot]")
                    and login.casefold() not in already
                    and login.casefold() not in reviewed_on_head)
    if missing:
        api.request("POST", f"{API}{prefix}/pulls/{number}/requested_reviewers",
                    {"reviewers": list(missing)})
    return missing


def _safe_merge_failure(exc: Exception) -> str:
    """Retain fixed GitHub categories and request IDs, never response bodies or secrets."""
    parts = str(exc).split(";")
    detail = parts[0]
    if not re.fullmatch(r"github_api_http_[1-5][0-9]{2}_[a-z_]+", detail):
        if detail in {"github_api_transport_error", "github_api_invalid_json", "github_graphql_error"}:
            return detail
        return f"merge_api_{type(exc).__name__}"
    safe_parts = [detail]
    for part in parts[1:]:
        if part.startswith("accepted_permissions="):
            value = "".join(ch for ch in part.split("=", 1)[1] if ch.isalnum() or ch in "_=,; -")[:160]
            if value:
                safe_parts.append(f"accepted_permissions={value}")
        elif part.startswith("github_request_id="):
            value = re.sub(r"[^A-Za-z0-9:_-]", "", part.split("=", 1)[1])[:80]
            if value:
                safe_parts.append(f"github_request_id={value}")
        elif part.startswith("retry_after_seconds="):
            value = part.split("=", 1)[1]
            if value.isdigit():
                safe_parts.append(f"retry_after_seconds={min(int(value), 604800)}")
        elif part in {"github_sso_header_present", "retry_after_present"}:
            safe_parts.append(part)
    return ";".join(safe_parts)



def inspect_ruleset_merge_blockers(api: GitHubAPI, repository: str, base_branch: str) -> dict:
    """Detect active ruleset update restrictions that cannot be bypassed by any actor.

    This is a diagnostic preflight only. It never edits rulesets or bypasses
    protection. If the token cannot inspect rulesets, the normal GitHub merge
    endpoint remains authoritative and its sanitized failure is recorded.
    """
    owner, name = repository.split("/", 1)
    if not callable(getattr(api, "pages", None)):
        return {"inspection": "unavailable", "reason": "ruleset_api_not_supported"}
    try:
        rulesets = api.pages(f"/repos/{owner}/{name}/rulesets?includes_parents=true")
    except RuntimeError as exc:
        detail = str(exc).split(";", 1)[0]
        status_code = getattr(exc, "status_code", None)
        if status_code in {403, 404} or detail.startswith("github_api_http_403_") or detail.startswith("github_api_http_404_"):
            return {"inspection": "unavailable", "reason": detail if detail.startswith("github_api_http_") else f"github_api_http_{status_code}_ruleset_inspection_unavailable"}
        raise

    if not callable(getattr(api, "get", None)):
        return {"inspection": "unavailable", "reason": "ruleset_api_not_supported"}
    repo_data = api.get(f"/repos/{owner}/{name}")
    default_branch = str(repo_data.get("default_branch", ""))
    branch_ref = f"refs/heads/{base_branch}"
    blockers = []
    inspected = []
    for item in rulesets:
        if not isinstance(item, dict) or item.get("enforcement") != "active":
            continue
        ruleset_id = item.get("id")
        if not isinstance(ruleset_id, int):
            continue
        detail = api.get(f"/repos/{owner}/{name}/rulesets/{ruleset_id}")
        conditions = detail.get("conditions") or {}
        ref_condition = conditions.get("ref_name") or {}
        includes = ref_condition.get("include") or ["~ALL"]
        excludes = ref_condition.get("exclude") or []

        def matches(pattern: str) -> bool:
            if pattern == "~ALL":
                return True
            if pattern == "~DEFAULT_BRANCH":
                return base_branch == default_branch
            return fnmatch.fnmatchcase(branch_ref, pattern) or fnmatch.fnmatchcase(base_branch, pattern)

        if not any(matches(pattern) for pattern in includes):
            continue
        if any(matches(pattern) for pattern in excludes):
            continue
        update_rule = any(
            isinstance(rule, dict) and rule.get("type") == "update"
            for rule in (detail.get("rules") or [])
        )
        if not update_rule:
            continue
        bypass_actors = detail.get("bypass_actors") or []
        inspected.append({"id": ruleset_id, "name": str(detail.get("name", "")),
                          "bypass_actor_count": len(bypass_actors)})
        if not bypass_actors:
            blockers.append({
                "id": ruleset_id,
                "name": str(detail.get("name", "")),
                "reason": "active_update_rule_has_no_bypass_actors",
            })
    return {
        "inspection": "complete",
        "active_update_rules": inspected,
        "blockers": blockers,
    }


def execute_gate(api: GitHubAPI, repository: str, number: int, policy: MergePolicy, execute: bool, ledger_token: str | None = None, *, evidence_api: GitHubAPI | None = None, review_api: GitHubAPI | None = None, merge_fallback_api: GitHubAPI | None = None) -> dict:
    if execute and (not policy.enabled or policy.dry_run):
        raise RuntimeError("Execution refused: policy must explicitly set enabled=true and dry_run=false")
    effective = policy if execute else replace(policy, dry_run=True)
    # Compatibility only for older callers. This value is intentionally ignored:
    # the dedicated merge client (`api`) is always the sole merge writer.
    reviewer_api = review_api or evidence_api or api
    merge_token = getattr(api, "token", None)
    evidence_token = getattr(evidence_api, "token", None)
    reviewer_token = getattr(reviewer_api, "token", None)
    shared_token = bool(
        isinstance(merge_token, str) and merge_token
        and (evidence_token == merge_token or reviewer_token == merge_token)
    )
    if execute and (
        evidence_api is None or evidence_api is api or reviewer_api is api or shared_token
    ):
        raise RuntimeError("Execution refused: publisher evidence/review and dedicated merge identities must be separate")
    if execute and (
        not isinstance(ledger_token, str) or not ledger_token.strip()
        or (isinstance(merge_token, str) and merge_token and ledger_token == merge_token)
        or (isinstance(evidence_token, str) and evidence_token and ledger_token == evidence_token)
        or (isinstance(reviewer_token, str) and reviewer_token and ledger_token == reviewer_token)
    ):
        raise RuntimeError("Execution refused: central ledger and publisher/merge identities must be separate")
    if execute:
        request_auditor_review(reviewer_api, repository, number, effective)
    evidence = collect_evidence(api, repository, number, effective, ledger_token=ledger_token, evidence_api=evidence_api)
    decision = evaluate_merge(evidence, effective)
    audit = serialize_merge_audit(decision)
    persist_audit(reviewer_api, repository, number, audit)
    result = {"decision": json.loads(audit), "merged": False}
    if not execute or not decision.should_merge: return result
    # Re-fetch every evidence source immediately before merging to close the race.
    fresh = collect_evidence(api, repository, number, effective, ledger_token=ledger_token, evidence_api=evidence_api, fresh=True)
    fresh_decision = evaluate_merge(fresh, effective)
    fresh_audit = serialize_merge_audit(fresh_decision)
    persist_audit(reviewer_api, repository, number, fresh_audit)
    result["decision"] = json.loads(fresh_audit)
    if not fresh_decision.should_merge:
        result["merge_blocked_after_refresh"] = True
        return result
    owner, name = repository.split("/", 1)
    # Use the evidence credential for read-only ruleset inspection; it may have
    # broader metadata visibility than the narrowly scoped merge credential.
    preflight_api = evidence_api or api
    if isinstance(preflight_api, GitHubAPI):
        preflight_api.governor.invalidate()
    preflight = inspect_ruleset_merge_blockers(preflight_api, repository, fresh.base_branch)
    result["merge_preflight"] = preflight
    if preflight.get("blockers"):
        result.update(
            merged=False,
            merge_failed=True,
            merge_blocked_by_ruleset=True,
            failure="github_ruleset_update_restriction_no_bypass",
        )
        merge_sha = "blocked"
        reviewer_api.request("POST", f"{API}/repos/{owner}/{name}/issues/{number}/comments", {
            "body": "<!-- openfooty-merge-outcome:" + fresh_decision.audit_id + ":" + merge_sha + " -->\nOpenFooty guarded merge outcome: " + json.dumps(result, sort_keys=True)})
        return result
    merge_payload = {"merge_method": effective.merge_method, "sha": fresh.head_sha}
    try:
        merged, _ = api.request("PUT", f"{API}/repos/{owner}/{name}/pulls/{number}/merge", merge_payload)
    except RuntimeError as exc:
        merge_sha = "failed"
        result.update(merged=False, merge_failed=True, failure=_safe_merge_failure(exc))
    except Exception as exc:  # noqa: BLE001 - persist only a fixed failure category
        merge_sha = "failed"
        result.update(merged=False, merge_failed=True, failure=_safe_merge_failure(exc))
    else:
        result.update(merged=bool(merged.get("merged")), merge_sha=merged.get("sha"),
                      merge_message=merged.get("message"))
        merge_sha = merged.get("sha") or "none"
    reviewer_api.request("POST", f"{API}/repos/{owner}/{name}/issues/{number}/comments", {
        "body": "<!-- openfooty-merge-outcome:" + fresh_decision.audit_id + ":" + merge_sha + " -->\nOpenFooty guarded merge outcome: " + json.dumps(result, sort_keys=True)})
    return result

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate and optionally execute a guarded PR merge")
    parser.add_argument("--repository", required=True)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--policy", default="config/merge_policy.example.json")
    parser.add_argument("--execute", action="store_true", help="Requires enabled, non-dry-run merge policy")
    args = parser.parse_args(argv)
    governor = None
    cooldown_store = None
    try:
        policy = load_policy(args.policy, args.repository)
        ledger_token = os.environ.get("GITHUB_TOKEN", "").strip()
        merge_token = os.environ.get("OPENFOOTY_MERGE_TOKEN", "").strip()
        publisher_token = os.environ.get("TARGET_REPOSITORY_PUBLISHER_TOKEN", "").strip()
        secondary_publisher_token = os.environ.get("CYBER_GHORST_PUBLISHER_TOKEN", "").strip()
        if not ledger_token or not merge_token or not publisher_token:
            raise RuntimeError("Central ledger, dedicated merge, and publisher credentials are required")
        governor = GitHubRequestGovernor()
        cooldown_store = GitHubContentsLedgerStore(
            token=ledger_token, path="state/github-api-cooldowns.json",
            governor=governor, identity_label="ledger",
        )
        cooldown_state_load = restore_cooldowns(cooldown_store, governor)
        if cooldown_state_load != "loaded":
            # Do not probe publisher, auditor, or merge identities without the
            # persisted cooldown state that prevents repeated exhausted-account calls.
            cooldown_store = None
            raise RuntimeError("github_cooldown_state_unavailable")
        evidence_api = PublisherGitHubAPI(
            publisher_token, secondary_publisher_token,
            expected_primary_login=(os.environ.get("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN", "").strip() or "jacksonader003-ship-it"),
            expected_secondary_login=(os.environ.get("OPENFOOTY_EXPECTED_SECONDARY_PUBLISHER_LOGIN", "").strip() or "Cyber-Ghorst"),
            governor=governor,
        )
        os.environ["OPENFOOTY_TASK_EXECUTOR_LOGIN"] = evidence_api.verify_identity()
        api = GitHubAPI(merge_token, governor=governor, identity_label="merge")
        result = execute_gate(
            api, args.repository, args.pr, policy, args.execute,
            ledger_token=ledger_token, evidence_api=evidence_api,
            review_api=evidence_api,
        )
        result["github_cooldown_state_load"] = cooldown_state_load
        result["github_cooldown_state"] = persist_cooldown_state(cooldown_store, governor)
        result["github_request_governor"] = governor.snapshot()
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if not args.execute or result["merged"] or not result["decision"]["decision"]["should_merge"] else 1
    except Exception as exc:
        if cooldown_store is not None and governor is not None:
            persist_cooldown_state(cooldown_store, governor)
        print(f"merge gate failed closed: {type(exc).__name__}", file=sys.stderr)
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
