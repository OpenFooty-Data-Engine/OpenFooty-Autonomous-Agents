"""Live GitHub evidence, durable PR audit, and guarded merge execution."""
from __future__ import annotations
import argparse
from dataclasses import replace
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlparse
from openfooty_agents.coordinator.merge_gate import (
    MergeCheck, MergeEvidence, MergePolicy, MergeReview, MergeThread,
    evaluate_merge, serialize_merge_audit,
)
from openfooty_agents.coordinator.review import decode_review_checkpoint
from openfooty_agents.coordinator.scheduler import TaskStatus
from openfooty_agents.integrations.github_ledger import GitHubContentsLedgerStore
API = "https://api.github.com"
GRAPHQL = "https://api.github.com/graphql"

class GitHubAPI:
    def __init__(self, token: str, opener=urllib.request.urlopen):
        if not token: raise ValueError("GITHUB_TOKEN is required")
        self.token, self.opener = token, opener
    def request(self, method: str, url: str, payload: dict | None = None):
        body = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(url, data=body, method=method, headers={
            "Accept": "application/vnd.github+json", "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json",
            "User-Agent": "OpenFooty-Safe-Merge-Gate"})
        try:
            with self.opener(req, timeout=30) as response:
                raw = response.read()
                return (json.loads(raw.decode()) if raw else None), response.headers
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
            accepted = headers.get("X-Accepted-GitHub-Permissions", "")
            accepted = "".join(ch for ch in accepted if ch.isalnum() or ch in "_=,; -")[:160]
            if "resource not accessible" in message:
                reason = "resource_not_accessible"
            elif "saml" in message or headers.get("X-GitHub-SSO"):
                reason = "sso_authorization_required"
            elif "ip address" in message and ("allow" in message or "block" in message):
                reason = "ip_allowlist_blocked"
            elif "rate limit" in message or headers.get("Retry-After"):
                reason = "rate_limited"
            elif "outside collaborator" in message or "collaborator" in message:
                reason = "collaborator_access_restriction"
            elif exc.code == 403:
                reason = "forbidden"
            else:
                reason = "http_error"
            detail = f"github_api_http_{exc.code}_{reason}"
            if accepted:
                detail += f";accepted_permissions={accepted}"
            request_id = str(headers.get("X-GitHub-Request-Id", ""))
            request_id = re.sub(r"[^A-Za-z0-9:_-]", "", request_id)[:80]
            if request_id:
                detail += f";github_request_id={request_id}"
            if headers.get("X-GitHub-SSO"):
                detail += ";github_sso_header_present"
            if headers.get("Retry-After"):
                detail += ";retry_after_present"
            raise RuntimeError(detail) from None
        except (urllib.error.URLError, TimeoutError):
            raise RuntimeError("github_api_transport_error") from None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise RuntimeError("github_api_invalid_json") from None
    def get(self, path: str):
        return self.request("GET", API + path)[0]
    def pages(self, path: str) -> list[dict]:
        rows, url = [], API + path
        while url:
            page, headers = self.request("GET", url)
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

def load_policy(path: str, repository: str) -> MergePolicy:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if repository not in raw.get("allowed_repositories", []):
        raise ValueError(f"Repository is not allowlisted: {repository}")
    required = raw.get("required_checks_by_repository", {}).get(repository, [])
    if not required: raise ValueError(f"No required checks configured for {repository}")
    if raw.get("enabled") is True or raw.get("dry_run") is False:
        for key in ("auditor_logins", "owner_logins"):
            if any(not v or v.startswith("REPLACE_") for v in raw.get(key, [])):
                raise ValueError(f"Replace placeholder identities in {key} before enabling execution")
    return MergePolicy(
        version=str(raw["version"]), enabled=raw.get("enabled") is True,
        dry_run=raw.get("dry_run") is not False,
        allowed_repositories=tuple(raw.get("allowed_repositories", [])),
        allowed_base_branches=tuple(raw.get("allowed_base_branches", [])),
        required_checks=tuple(required), auditor_logins=tuple(raw.get("auditor_logins", [])),
        owner_logins=tuple(raw.get("owner_logins", [])),
        high_risk_paths=tuple(raw.get("high_risk_paths", [])),
        high_risk_prefixes=tuple(raw.get("high_risk_prefixes", [])),
        merge_method=raw.get("merge_method", "squash"))

_CONTROL_PLANE_RECONCILIATION_WORKFLOWS = {
    ".github/workflows/auditor-review-reconciliation.yml",
    ".github/workflows/merge-reconciliation.yml",
}


def _is_control_plane_reconciliation_check(reader, prefix: str, check: dict) -> bool:
    """Exclude only trusted self-reconciliation checks from merge prerequisites.

    The complete raw check inventory is still retained for completeness checks.
    Unknown checks named "reconcile" remain blocking; only a GitHub run whose
    repository path and workflow file match this explicit allowlist is excluded.
    """
    if check.get("name") != "reconcile":
        return False
    details_url = check.get("details_url", "")
    if not isinstance(details_url, str):
        return False
    parsed = urlparse(details_url)
    if parsed.scheme != "https" or parsed.netloc != "github.com":
        return False
    browser_repo_path = "/" + "/".join(prefix.split("/")[2:])
    expected_prefix = browser_repo_path + "/actions/runs/"
    if not parsed.path.startswith(expected_prefix):
        return False
    run_id = parsed.path[len(expected_prefix):].split("/", 1)[0]
    if not run_id.isdigit():
        return False
    try:
        run = reader.get(f"{prefix}/actions/runs/{run_id}")
    except Exception:
        # If provenance cannot be verified, retain the check as blocking.
        return False
    return isinstance(run, dict) and run.get("path") in _CONTROL_PLANE_RECONCILIATION_WORKFLOWS


def collect_evidence(api: GitHubAPI, repository: str, number: int, policy: MergePolicy, ledger_token: str | None = None, evidence_api: GitHubAPI | None = None) -> MergeEvidence:
    # Read PR/check/review evidence with the publisher credential; reserve the
    # dedicated merge credential for the final merge request only.
    reader = evidence_api or api
    owner, name = repository.split("/", 1)
    prefix = f"/repos/{owner}/{name}"
    ledger = GitHubContentsLedgerStore(token=ledger_token or api.token).load().snapshot
    checkpoints = []
    for task in ledger.tasks:
        if task.status not in (TaskStatus.AWAITING_REVIEW, TaskStatus.COMPLETED) or not task.checkpoint:
            continue
        try:
            candidate = decode_review_checkpoint(task.checkpoint)
        except ValueError:
            continue
        if candidate.repository == repository and candidate.pull_request == number:
            checkpoints.append(candidate)
    if len(checkpoints) != 1:
        raise RuntimeError("A unique awaiting-review task-ledger checkpoint is required")
    checkpoint = checkpoints[0]
    pr = reader.get(f"{prefix}/pulls/{number}")
    head, base = pr["head"]["sha"], pr["base"]["sha"]
    base_branch = pr["base"]["ref"]
    live_base = reader.get(f"{prefix}/branches/{quote(base_branch, safe='')}")
    live_base_sha = (live_base.get("commit") or {}).get("sha", "") if isinstance(live_base, dict) else ""
    tree = reader.get(f"{prefix}/commits/{head}")["commit"]["tree"]["sha"]
    check_data = reader.get(f"{prefix}/commits/{head}/check-runs?per_page=100")
    raw_checks = check_data.get("check_runs", [])
    latest_checks = {}
    for item in sorted(
        (
            item for item in raw_checks
            if isinstance(item, dict)
            and not _is_control_plane_reconciliation_check(reader, prefix, item)
        ),
        key=lambda item: item.get("completed_at") or item.get("started_at") or item.get("created_at") or "",
        reverse=True,
    ):
        latest_checks.setdefault(item.get("name", ""), item)
    checks = tuple(MergeCheck(item.get("name", ""), item.get("head_sha", ""),
                              item.get("status", ""), item.get("conclusion") or "")
                   for item in latest_checks.values())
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
    threads, cursor = [], None
    while True:
        data = reader.graphql(query, {"owner": owner, "name": name, "number": number, "cursor": cursor})
        connection = data["repository"]["pullRequest"]["reviewThreads"]
        threads.extend(MergeThread(n["id"], bool(n["isResolved"])) for n in connection["nodes"])
        page = connection["pageInfo"]
        if not page["hasNextPage"]: break
        cursor = page["endCursor"]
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
        live_base_sha=live_base_sha)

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


def _is_github_forbidden_error(exc: Exception) -> bool:
    """Recognize sanitized GitHub 403 diagnostics without matching other failures."""
    detail = str(exc).split(";", 1)[0]
    return detail == "github_api_http_403" or detail.startswith("github_api_http_403_")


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
        elif part in {"github_sso_header_present", "retry_after_present"}:
            safe_parts.append(part)
    return ";".join(safe_parts)


def execute_gate(api: GitHubAPI, repository: str, number: int, policy: MergePolicy, execute: bool, ledger_token: str | None = None, *, evidence_api: GitHubAPI | None = None, review_api: GitHubAPI | None = None, merge_fallback_api: GitHubAPI | None = None) -> dict:
    if execute and (not policy.enabled or policy.dry_run):
        raise RuntimeError("Execution refused: policy must explicitly set enabled=true and dry_run=false")
    effective = policy if execute else replace(policy, dry_run=True)
    reviewer_api = review_api or evidence_api or api
    if execute:
        request_auditor_review(reviewer_api, repository, number, effective)
    evidence = collect_evidence(api, repository, number, effective, ledger_token=ledger_token, evidence_api=evidence_api)
    decision = evaluate_merge(evidence, effective)
    audit = serialize_merge_audit(decision)
    persist_audit(reviewer_api, repository, number, audit)
    result = {"decision": json.loads(audit), "merged": False}
    if not execute or not decision.should_merge: return result
    # Re-fetch every evidence source immediately before merging to close the race.
    fresh = collect_evidence(api, repository, number, effective, ledger_token=ledger_token, evidence_api=evidence_api)
    fresh_decision = evaluate_merge(fresh, effective)
    fresh_audit = serialize_merge_audit(fresh_decision)
    persist_audit(reviewer_api, repository, number, fresh_audit)
    result["decision"] = json.loads(fresh_audit)
    if not fresh_decision.should_merge:
        result["merge_blocked_after_refresh"] = True
        return result
    owner, name = repository.split("/", 1)
    merge_payload = {"merge_method": effective.merge_method, "sha": fresh.head_sha}
    try:
        merged, _ = api.request("PUT", f"{API}/repos/{owner}/{name}/pulls/{number}/merge", merge_payload)
    except RuntimeError as exc:
        # The verified publisher credential is a safe fallback if the dedicated
        # merge token lacks effective PR-write/bypass permission. The independent
        # exact-head review and merge gate have already been revalidated.
        if _is_github_forbidden_error(exc) and merge_fallback_api is not None:
            try:
                merged, _ = merge_fallback_api.request(
                    "PUT", f"{API}/repos/{owner}/{name}/pulls/{number}/merge", merge_payload)
            except Exception as fallback_exc:  # noqa: BLE001 - persist fixed categories only
                merge_sha = "failed"
                result.update(merged=False, merge_failed=True,
                              failure=_safe_merge_failure(exc),
                              fallback_failure=_safe_merge_failure(fallback_exc))
            else:
                result.update(merged=bool(merged.get("merged")), merge_sha=merged.get("sha"),
                              merge_message=merged.get("message"), merge_credential_fallback=True,
                              initial_merge_failure=_safe_merge_failure(exc))
                merge_sha = merged.get("sha") or "none"
        else:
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
    try:
        policy = load_policy(args.policy, args.repository)
        ledger_token = os.environ.get("GITHUB_TOKEN", "").strip()
        merge_token = os.environ.get("OPENFOOTY_MERGE_TOKEN", "").strip()
        if not ledger_token or not merge_token:
            raise RuntimeError("Central ledger and dedicated merge credentials are required")
        api = GitHubAPI(merge_token)
        result = execute_gate(
            api, args.repository, args.pr, policy, args.execute,
            ledger_token=ledger_token,
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if not args.execute or result["merged"] or not result["decision"]["decision"]["should_merge"] else 1
    except Exception as exc:
        print(f"merge gate failed closed: {type(exc).__name__}", file=sys.stderr)
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
