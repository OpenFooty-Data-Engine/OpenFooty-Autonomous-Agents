"""Independent exact-head audit and standard-API auto-merge for control-plane PRs.

This module only reads PR diffs and check evidence. It never checks out or
executes PR code. The workflow runs this trusted module from the default branch.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
\nfrom openfooty_agents.coordinator.github_merge_runtime import inspect_ruleset_merge_blockers\n
API = "https://api.github.com"
REQUIRED_CHECKS = (
    # GitHub exposes workflow job names as check runs, not workflow display names.
    "unit-tests",
    "offline-runtime-acceptance",
)
TRUSTED_AUDITORS = {
    "github-actions[bot]",
    "CyGhJa002",
    "openfooty-independent-auditor[bot]",
}
HIGH_RISK_PREFIXES = (
    ".github/workflows/",
    "config/",
    "openfooty_agents/coordinator/",
    "openfooty_agents/integrations/",
    "openfooty_agents/policies/",
    "openfooty_agents/recovery/",
    "openfooty_agents/providers/",
    "tests/",
)
SECRET_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"-----BEGIN (?:RSA|OPENSSH|EC|PRIVATE) KEY-----",
    r"\bgh[pousr]_[A-Za-z0-9]{30,}\b",
    r"\bgithub_pat_[A-Za-z0-9_]{30,}\b",
    r"\bAKIA[0-9A-Z]{16}\b",
    r"\bAIza[0-9A-Za-z_\-]{30,}\b",
    r"\bsk-[A-Za-z0-9]{24,}\b",
))


class AutomationBlocked(RuntimeError):
    """A PR failed a deterministic automation gate."""


class GitHubAPIError(RuntimeError):
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"GitHub API returned HTTP {status_code}")


class GitHubAPI:
    def __init__(self, token: str):
        if not isinstance(token, str) or not token.strip():
            raise ValueError("GitHub token is required")
        self.token = token.strip()

    def request(self, method: str, path: str, payload=None):
        url = path if path.startswith("https://") else API + path
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = Request(url, data=data, method=method, headers={
            "Authorization": "Bearer " + self.token,
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "OpenFooty-Autonomous-Agents",
        })
        try:
            with urlopen(req, timeout=25) as response:
                raw = response.read()
        except HTTPError as exc:
            raise GitHubAPIError(exc.code) from None
        except (URLError, TimeoutError):
            raise RuntimeError("GitHub API transport failed") from None
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise RuntimeError("GitHub API returned invalid JSON") from None

    def get(self, path: str):
        return self.request("GET", path)

    def pages(self, path: str):
        # Every automation decision is bounded to the first 100 records. If the
        # API says more exist, callers fail closed instead of silently truncating.
        result = self.get(path)
        if not isinstance(result, list):
            raise RuntimeError("GitHub API returned an invalid list response")
        return result

    def graphql(self, query: str, variables: dict):
        payload = self.request("POST", "https://api.github.com/graphql", {
            "query": query, "variables": variables,
        })
        if payload.get("errors"):
            raise RuntimeError("GitHub review-thread query failed")
        return payload.get("data") or {}


def _repo_parts(repository: str):
    parts = repository.split("/", 1)
    if len(parts) != 2 or not all(parts):
        raise ValueError("GITHUB_REPOSITORY is invalid")
    return parts[0], parts[1]


def _event_pr(api: GitHubAPI, repository: str, event: dict):
    owner, name = _repo_parts(repository)
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    if event_name == "pull_request":
        pr = event.get("pull_request") or {}
        number = pr.get("number")
        sha = (pr.get("head") or {}).get("sha")
        return number, sha
    run = event.get("workflow_run") or {}
    sha = run.get("head_sha")
    pull_requests = run.get("pull_requests") or []
    if len(pull_requests) == 1:
        return pull_requests[0].get("number"), sha
    if not isinstance(sha, str) or not sha:
        return None, None
    linked = api.pages(f"/repos/{owner}/{name}/commits/{sha}/pulls?per_page=100")
    matches = [
        item for item in linked
        if (item.get("base") or {}).get("ref") == "main"
        and (item.get("head") or {}).get("sha") == sha
    ]
    if len(matches) != 1:
        return None, sha
    return matches[0].get("number"), sha


def _check_threads(api: GitHubAPI, repository: str, number: int) -> None:
    owner, name = _repo_parts(repository)
    query = """
    query($owner:String!, $name:String!, $number:Int!) {
      repository(owner:$owner, name:$name) {
        pullRequest(number:$number) {
          reviewThreads(first:100) {
            nodes { isResolved }
            pageInfo { hasNextPage }
          }
        }
      }
    }
    """
    data = api.graphql(query, {"owner": owner, "name": name, "number": number})
    pr = ((data.get("repository") or {}).get("pullRequest") or {})
    threads = pr.get("reviewThreads") or {}
    if threads.get("pageInfo", {}).get("hasNextPage"):
        raise AutomationBlocked("Review-thread inventory is incomplete")
    if any(node.get("isResolved") is not True for node in threads.get("nodes", [])):
        raise AutomationBlocked("Unresolved review threads remain")


def inspect_pr(api: GitHubAPI, repository: str, number: int, expected_head_sha: str | None = None):
    owner, name = _repo_parts(repository)
    prefix = f"/repos/{owner}/{name}"
    pr = api.get(f"{prefix}/pulls/{number}")
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    head_sha = head.get("sha", "")
    if (
        pr.get("state") != "open" or pr.get("draft") is True or pr.get("merged") is True
        or base.get("ref") != "main"
        or (head.get("repo") or {}).get("full_name") != repository
        or not isinstance(head_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", head_sha)
    ):
        raise AutomationBlocked("PR is not an open same-repository PR targeting main")
    if expected_head_sha and head_sha != expected_head_sha:
        raise AutomationBlocked("PR head changed after the triggering event")

    files = api.pages(f"{prefix}/pulls/{number}/files?per_page=100")
    if len(files) != pr.get("changed_files"):
        raise AutomationBlocked("Changed-file inventory is incomplete")
    if len(files) > 100:
        raise AutomationBlocked("PR exceeds the bounded changed-file audit limit")
    paths = tuple(sorted(
        item.get("filename", "") for item in files
        if isinstance(item.get("filename"), str) and item.get("filename")
    ))
    if len(paths) != len(files):
        raise AutomationBlocked("PR contains an invalid changed-file entry")
    additions = sum(int(item.get("additions", 0) or 0) for item in files)
    deletions = sum(int(item.get("deletions", 0) or 0) for item in files)
    if additions + deletions > 5000:
        raise AutomationBlocked("PR exceeds the bounded diff-size audit limit")

    for item in files:
        patch = item.get("patch")
        if patch is None:
            raise AutomationBlocked("A changed file has no inspectable text diff")
        for pattern in SECRET_PATTERNS:
            if pattern.search(patch):
                raise AutomationBlocked("Diff contains a possible credential or private key")
        path = item.get("filename", "")
        if path.startswith(".github/workflows/"):
            if re.search(r"(?im)^\s*permissions:\s*write-all\s*$", patch):
                raise AutomationBlocked("Workflow requests unrestricted write permissions")
            if "--admin" in patch or "gh pr merge --admin" in patch:
                raise AutomationBlocked("Workflow attempts to bypass branch protection")
            if "pull_request_target" in patch and "actions/checkout" in patch:
                raise AutomationBlocked("Workflow combines pull_request_target with checkout")

    check_data = api.get(f"{prefix}/commits/{head_sha}/check-runs?per_page=100")
    checks = check_data.get("check_runs") or []
    if check_data.get("total_count") != len(checks):
        raise AutomationBlocked("Check-run inventory is incomplete")
    # Select the latest attempt for each check name. GitHub retains failed
    # earlier attempts after a successful rerun on the same commit.
    latest_checks = {}
    for check in sorted(
        checks,
        key=lambda item: item.get("completed_at") or item.get("started_at") or item.get("created_at") or "",
        reverse=True,
    ):
        latest_checks.setdefault(check.get("name", ""), check)
    required = {name: latest_checks.get(name) for name in REQUIRED_CHECKS}
    if any(check is None for check in required.values()):
        raise AutomationBlocked("Required runtime checks are missing")
    for name, check in required.items():
        if (check.get("head_sha") != head_sha or check.get("status") != "completed"
            or check.get("conclusion") != "success"):
            raise AutomationBlocked(f"Required check is not successful on exact head: {name}")
    for name, check in latest_checks.items():
        if name == "Agent Role - Independent Auditor":
            continue  # this workflow's own check is necessarily in progress
        if (check.get("head_sha") != head_sha or check.get("status") != "completed"
            or check.get("conclusion") not in {"success", "skipped"}):
            raise AutomationBlocked(f"Check is incomplete or unsuccessful: {name or 'unnamed'}")

    high_risk = any(path.startswith(HIGH_RISK_PREFIXES) for path in paths)
    base_ref = api.get(f"{prefix}/git/ref/heads/main")
    current_base_sha = (base_ref.get("object") or {}).get("sha", "")
    if not current_base_sha or base.get("sha") != current_base_sha:
        raise AutomationBlocked("PR base branch moved; update the branch and rerun checks")
    if ".github/workflows/coordinator-cycle.yml" in paths:
        content = api.get(f"{prefix}/contents/.github/workflows/coordinator-cycle.yml?ref={head_sha}")
        import base64
        raw = base64.b64decode(content.get("content", "")).decode("utf-8")
        if ("OPENFOOTY_PRODUCTION_DISPATCH_ENABLED" not in raw
            or "OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED" not in raw):
            raise AutomationBlocked("Production dispatch interlocks were weakened")

    _check_threads(api, repository, number)
    reviews = api.pages(f"{prefix}/pulls/{number}/reviews?per_page=100")
    if len(reviews) >= 100:
        raise AutomationBlocked("Review inventory exceeds the bounded audit limit")
    return {
        "pr": pr,
        "head_sha": head_sha,
        "paths": paths,
        "high_risk": high_risk,
        "checks": checks,
        "reviews": reviews,
        "audit_id": hashlib.sha256(
            (repository + "|" + str(number) + "|" + head_sha + "|" + "|".join(paths)).encode("utf-8")
        ).hexdigest()[:24],
    }


def _latest_reviews(reviews):
    latest = {}
    for review in reviews:
        login = (review.get("user") or {}).get("login", "")
        if login:
            latest[login] = review
    return latest


def audit_pr(api: GitHubAPI, repository: str, number: int, expected_head_sha: str | None = None):
    evidence = inspect_pr(api, repository, number, expected_head_sha)
    author = ((evidence["pr"].get("user") or {}).get("login") or "")
    if author in TRUSTED_AUDITORS:
        raise AutomationBlocked("Auditor identity cannot approve its own PR")
    latest = _latest_reviews(evidence["reviews"])
    for login in TRUSTED_AUDITORS:
        review = latest.get(login)
        if review and review.get("commit_id") == evidence["head_sha"] and review.get("state") == "CHANGES_REQUESTED":
            raise AutomationBlocked("A trusted auditor requested changes on the exact head")
    current = latest.get("github-actions[bot]")
    if current and current.get("commit_id") == evidence["head_sha"] and current.get("state") == "APPROVED":
        return {"status": "already_approved", "audit_id": evidence["audit_id"], "head_sha": evidence["head_sha"]}
    owner, name = _repo_parts(repository)
    body = (
        "Independent automated audit passed. "
        f"Exact head: {evidence['head_sha']}. "
        f"Risk tier: {'high' if evidence['high_risk'] else 'low'}. "
        f"Complete check inventory: {len(evidence['checks'])}. "
        f"Audit ID: {evidence['audit_id']}. "
        "No PR code was executed by the auditor; merge still requires the standard GitHub merge API."
    )
    api.request("POST", f"/repos/{owner}/{name}/pulls/{number}/reviews", {
        "event": "APPROVE", "body": body,
    })
    return {"status": "approved", "audit_id": evidence["audit_id"], "head_sha": evidence["head_sha"]}


def merge_pr(api: GitHubAPI, repository: str, number: int, expected_head_sha: str | None = None):
    evidence = inspect_pr(api, repository, number, expected_head_sha)
    latest = _latest_reviews(evidence["reviews"])
    for login in TRUSTED_AUDITORS:
        review = latest.get(login) or {}
        if review.get("state") == "CHANGES_REQUESTED" and review.get("commit_id") == evidence["head_sha"]:
            raise AutomationBlocked("A trusted auditor requested changes on the exact head")
    approvals = [
        login for login in TRUSTED_AUDITORS
        if (latest.get(login) or {}).get("state") == "APPROVED"
        and (latest.get(login) or {}).get("commit_id") == evidence["head_sha"]
    ]
    if not approvals:
        raise AutomationBlocked("No trusted exact-head approval exists")
    # Read-only ruleset preflight prevents repeated doomed merge attempts when
    # an active update restriction has no bypass actor configured.
    base_branch = ((evidence["pr"].get("base") or {}).get("ref") or "main")
    preflight = inspect_ruleset_merge_blockers(api, repository, base_branch)
    if preflight.get("blockers"):
        raise AutomationBlocked("Active ruleset update restriction has no bypass actors")
    owner, name = _repo_parts(repository)
    try:
        result = api.request("PUT", f"/repos/{owner}/{name}/pulls/{number}/merge", {
            "sha": evidence["head_sha"],
        })
    except GitHubAPIError as exc:
        if exc.status_code in {405, 409, 422}:
            raise AutomationBlocked("GitHub branch protection or merge preconditions prevented this merge") from None
        raise
    if result.get("merged") is not True:
        raise AutomationBlocked("GitHub did not confirm the PR merge")
    return {
        "status": "merged", "merge_sha": result.get("sha", ""),
        "audit_id": evidence["audit_id"], "risk_tier": "high" if evidence["high_risk"] else "low",
    }


def list_open_prs(api: GitHubAPI, repository: str):
    owner, name = _repo_parts(repository)
    prs = api.pages(f"/repos/{owner}/{name}/pulls?state=open&base=main&per_page=100")
    if len(prs) >= 100:
        raise AutomationBlocked("Open PR inventory exceeds the bounded automation limit")
    return prs


def audit_open_prs(api: GitHubAPI, repository: str):
    results = []
    for pr in list_open_prs(api, repository):
        number = pr.get("number")
        if not isinstance(number, int):
            continue
        try:
            result = audit_pr(api, repository, number, (pr.get("head") or {}).get("sha"))
        except AutomationBlocked as exc:
            results.append({"number": number, "status": "blocked", "reason": str(exc)[:160]})
        else:
            results.append({"number": number, **result})
    return results


def merge_open_prs(api: GitHubAPI, repository: str):
    results = []
    for pr in list_open_prs(api, repository):
        number = pr.get("number")
        if not isinstance(number, int):
            continue
        try:
            result = merge_pr(api, repository, number, (pr.get("head") or {}).get("sha"))
        except AutomationBlocked as exc:
            results.append({"number": number, "status": "blocked", "reason": str(exc)[:160]})
        else:
            results.append({"number": number, **result})
    return results


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args not in (["audit"], ["merge"], ["audit-open"], ["merge-open"]):
        print(json.dumps({"ok": False, "error": "unsupported_arguments"}))
        return 2
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    event_path = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    if not repository or not token or not event_path:
        print(json.dumps({"ok": False, "error": "required_github_context_missing"}))
        return 2
    try:
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        api = GitHubAPI(token)
        if args[0] == "audit-open":
            results = audit_open_prs(api, repository)
            print(json.dumps({"ok": True, "results": results}, sort_keys=True))
            return 0
        if args[0] == "merge-open":
            results = merge_open_prs(api, repository)
            print(json.dumps({"ok": True, "results": results}, sort_keys=True))
            return 0
        number, expected_head = _event_pr(api, repository, event)
        if not isinstance(number, int) or isinstance(number, bool):
            print(json.dumps({"ok": True, "status": "no_linked_pr"}))
            return 0
        result = audit_pr(api, repository, number, expected_head) if args[0] == "audit" else merge_pr(api, repository, number, expected_head)
        print(json.dumps({"ok": True, **result}, sort_keys=True))
        return 0
    except AutomationBlocked as exc:
        print(json.dumps({"ok": True, "status": "blocked", "reason": str(exc)[:180]}))
        return 0
    except Exception as exc:  # noqa: BLE001 - never expose API bodies or credentials
        print(json.dumps({"ok": False, "error": f"central_pr_automation_{type(exc).__name__}"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
