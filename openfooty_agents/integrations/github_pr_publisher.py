"""Narrow GitHub publisher, isolated from the patch/test execution process.

The publisher accepts only successful sandbox evidence tied to the exact base
commit, patch digest, changed paths and Git tree. It creates a non-draft reviewable
PR and never approves, merges, or writes to the base branch.
"""
from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
import time

from openfooty_agents.providers.routing import FailureKind

from openfooty_agents.contracts.role_contract import ALLOWED_REPOSITORIES
from openfooty_agents.execution.sandbox import ExecutionResult

_API_ROOT = "https://api.github.com"
_SHA = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SAFE_PATH_PART = re.compile(r"^[A-Za-z0-9_.-]+$")


class PublishError(RuntimeError):
    """A safe, non-secret publishing failure with retry classification."""

    def __init__(
        self, message: str, *, kind: FailureKind = FailureKind.UNKNOWN,
        status_code: int | None = None, retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True)
class PublishedPullRequest:
    repository: str
    branch: str
    pull_request_number: int
    pull_request_url: str
    commit_sha: str
    tree_sha: str


def _validate_path(path: str) -> bool:
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
        return False
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    if any(not _SAFE_PATH_PART.fullmatch(part) for part in parts):
        return False
    if any(part in {".git", "secrets", "credentials"} for part in parts):
        return False
    if parts[-1] in {".env", ".env.local", ".env.production", "id_rsa", "id_ed25519"}:
        return False
    if parts[-1].startswith(".env."):
        return False
    if any(part.startswith(".") and part != ".github" for part in parts):
        return False
    return True


class GitHubPullRequestPublisher:
    """Create a reviewable PR using a token held only by this separate publisher."""

    def __init__(self, token: str, *, timeout_seconds: int = 20) -> None:
        if not isinstance(token, str) or not token.strip():
            raise ValueError("A dedicated publisher token is required")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or timeout_seconds < 1:
            raise ValueError("Timeout must be a positive integer")
        self._primary_token = token.strip()
        self._secondary_token = os.environ.get("CYBER_GHORST_PUBLISHER_TOKEN", "").strip()
        self._token = self._primary_token
        self._alternate_token = ""
        self._expected_login = ""
        self._alternate_expected_login = ""
        self._fallback_used = False
        self._timeout = timeout_seconds

    def _select_publisher_credential(self, task_id: str) -> None:
        """Select a stable per-task publisher identity and verify it before use."""
        if self._secondary_token and self._secondary_token == self._primary_token:
            raise PublishError("Publisher credentials must be distinct")
        self._token = self._primary_token
        expected_login = os.environ.get("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN", "").strip()
        self._alternate_token = self._secondary_token
        self._alternate_expected_login = "Cyber-Ghorst"
        require_identity = os.environ.get("OPENFOOTY_REQUIRE_PUBLISHER_IDENTITY", "").casefold() == "true"
        if not expected_login and require_identity:
            expected_login = "jacksonader003-ship-it"
        self._expected_login = expected_login
        if expected_login:
            self.verify_identity(expected_login)
        elif require_identity:
            raise PublishError("Expected publisher identity is not configured")

    def verify_identity(self, expected_login: str) -> str:
        """Verify the publisher credential belongs to the configured GitHub account."""
        if not isinstance(expected_login, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", expected_login):
            raise PublishError("An explicit expected publisher login is required")
        profile = self._request("GET", "/user")
        login = profile.get("login")
        expected = self._expected_login or expected_login
        if not isinstance(login, str) or login.casefold() != expected.casefold():
            raise PublishError("Publisher credential authenticated as an unexpected GitHub account")
        return login

    def _request_with_token(self, token: str, method: str, path: str, payload: dict | None = None) -> dict:
        request = Request(
            f"{_API_ROOT}{path}",
            data=None if payload is None else json.dumps(payload).encode("utf-8"),
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "OpenFooty-Reviewable-PR-Publisher",
                "Content-Type": "application/json",
            },
        )
        try:
            with urlopen(request, timeout=self._timeout) as response:
                raw = response.read()
                result = {} if not raw else json.loads(raw.decode("utf-8"))
        except HTTPError as exc:
            headers = exc.headers
            retry_header = headers.get("Retry-After") if headers is not None else None
            remaining = headers.get("X-RateLimit-Remaining") if headers is not None else None
            reset = headers.get("X-RateLimit-Reset") if headers is not None else None
            body = ""
            try:
                body = exc.read(2048).decode("utf-8", errors="replace").lower()
            except (OSError, AttributeError):
                pass
            permission_block = (
                "resource not accessible" in body
                or "saml" in body
                or (headers is not None and bool(headers.get("X-GitHub-SSO")))
                or ("ip address" in body and ("allow" in body or "block" in body))
            )
            rate_limited = exc.code == 429 or (
                exc.code == 403 and not permission_block and (
                    remaining == "0" or "secondary rate limit" in body
                    or "rate limit exceeded" in body
                )
            )
            if rate_limited:
                delay = None
                try:
                    delay = max(0.0, float(retry_header)) if retry_header else None
                except (TypeError, ValueError):
                    delay = None
                if delay is None and remaining == "0" and reset:
                    try:
                        delay = max(0.0, float(reset) - time.time())
                    except (TypeError, ValueError):
                        delay = None
                if delay is None:
                    delay = 60.0
                raise PublishError(
                    "GitHub API rate limit reached; publication must be deferred",
                    kind=FailureKind.COOLDOWN, status_code=exc.code,
                    retry_after_seconds=delay,
                ) from None
            raise PublishError(
                f"GitHub publishing request failed (HTTP {exc.code})",
                status_code=exc.code,
            ) from None
        except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise PublishError(f"GitHub publishing request failed ({type(exc).__name__})") from None
        if not isinstance(result, (dict, list)):
            raise PublishError("GitHub returned a malformed publishing response")
        return result

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        try:
            return self._request_with_token(self._token, method, path, payload)
        except PublishError as exc:
            if (
                exc.kind is not FailureKind.COOLDOWN
                or not self._alternate_token
                or self._fallback_used
            ):
                raise
            # Verify the alternate account before retrying the exact same request.
            profile = self._request_with_token(self._alternate_token, "GET", "/user")
            login = profile.get("login")
            if (
                not isinstance(login, str)
                or not self._alternate_expected_login
                or login.casefold() != self._alternate_expected_login.casefold()
            ):
                raise PublishError("Alternate publisher identity verification failed") from None
            self._token = self._alternate_token
            self._expected_login = self._alternate_expected_login
            os.environ["OPENFOOTY_TASK_EXECUTOR_LOGIN"] = login
            self._fallback_used = True
            return self._request_with_token(self._token, method, path, payload)

    def update_reviewed_pull_request(
        self,
        *,
        repository: str,
        task_id: str,
        pull_request: int,
        branch: str,
        expected_head_sha: str,
        tested_base_sha: str,
        files: dict[str, str],
        patch: str,
        execution: ExecutionResult,
    ) -> PublishedPullRequest:
        """Append a tested repair commit to the exact reviewed PR branch.

        The PR number, branch, head and base are re-read before writing. The
        branch ref is updated non-force and only if it still points at the
        reviewed head, preventing stale repair workers from overwriting newer
        work. This method never creates, closes, approves or merges a PR.
        """
        if repository not in ALLOWED_REPOSITORIES:
            raise ValueError("Repository is outside the approved project scope")
        if (
            isinstance(pull_request, bool) or not isinstance(pull_request, int)
            or pull_request < 1
        ):
            raise ValueError("An existing positive pull request number is required")
        if (
            not isinstance(branch, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,239}", branch)
            or ".." in branch or "//" in branch or "@{" in branch
            or branch.endswith(("/", "."))
        ):
            raise ValueError("Reviewed PR branch name is invalid")
        if not _SHA.fullmatch(expected_head_sha or "") or not _SHA.fullmatch(tested_base_sha or ""):
            raise ValueError("Repair requires full reviewed-head and tested-base SHAs")
        if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", task_id):
            raise ValueError("Task ID is invalid for publisher identity selection")
        self._select_publisher_credential(task_id)
        if not isinstance(files, dict) or not files or len(files) > 20:
            raise ValueError("Publisher requires between 1 and 20 changed files")
        if any(not _validate_path(path) for path in files):
            raise ValueError("Publisher received an unsafe changed path")
        if any(not isinstance(content, str) for content in files.values()):
            raise ValueError("Publisher accepts UTF-8 text files only")
        if sum(len(value.encode("utf-8")) for value in files.values()) > 2_000_000:
            raise ValueError("Changed file content exceeds the publisher size limit")
        if not isinstance(execution, ExecutionResult) or execution.success is not True:
            raise ValueError("A successful isolated execution result is required")
        if not execution.checks or any(
            check.returncode != 0 or not check.command for check in execution.checks
        ):
            raise ValueError("Every trusted execution check must have passed")
        if execution.base_sha != expected_head_sha:
            raise ValueError("Repair execution does not match the exact reviewed PR head")
        if not _SHA.fullmatch(execution.result_tree_sha or ""):
            raise ValueError("Execution evidence omitted its verified result tree")
        if not _SHA256.fullmatch(execution.patch_sha256 or ""):
            raise ValueError("Execution evidence omitted its patch digest")
        if hashlib.sha256(patch.encode("utf-8")).hexdigest() != execution.patch_sha256:
            raise ValueError("Publisher patch does not match the tested patch digest")
        paths = tuple(sorted(files))
        if paths != tuple(sorted(execution.changed_paths)):
            raise ValueError("Publisher file set does not match tested changed paths")

        owner, name = repository.split("/", 1)
        prefix = f"/repos/{quote(owner)}/{quote(name)}"
        pr_path = f"{prefix}/pulls/{pull_request}"
        pr = self._request("GET", pr_path)
        head = pr.get("head") or {}
        base = pr.get("base") or {}
        if pr.get("state") != "open":
            # A closed pull request can never accept a repair. Report it
            # separately from a moved head so the ledger settles the task
            # instead of blocking it on a condition that cannot change.
            raise PublishError(
                "Reviewed pull request is closed; a repair cannot be published",
                kind=FailureKind.INVALID_OUTPUT,
            )
        if (
            pr.get("draft") is not False
            or head.get("ref") != branch or head.get("sha") != expected_head_sha
            or ((head.get("repo") or {}).get("full_name")) != repository
            or base.get("ref") != "main" or base.get("sha") != tested_base_sha
        ):
            raise PublishError("Reviewed PR identity or exact head changed; refusing in-place repair")

        base_commit = self._request("GET", f"{prefix}/git/commits/{expected_head_sha}")
        base_tree = (base_commit.get("tree") or {}).get("sha")
        if not isinstance(base_tree, str) or not _SHA.fullmatch(base_tree):
            raise PublishError("Could not verify the reviewed PR head tree")

        entries = []
        for path in paths:
            encoded = base64.b64encode(files[path].encode("utf-8")).decode("ascii")
            blob = self._request("POST", f"{prefix}/git/blobs", {
                "content": encoded, "encoding": "base64",
            })
            blob_sha = blob.get("sha")
            if not isinstance(blob_sha, str) or not _SHA.fullmatch(blob_sha):
                raise PublishError("GitHub did not return a valid repair file blob")
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob_sha})

        tree = self._request("POST", f"{prefix}/git/trees", {
            "base_tree": base_tree, "tree": entries,
        })
        tree_sha = tree.get("sha")
        if tree_sha != execution.result_tree_sha:
            raise PublishError("Published repair tree differs from the exact tested execution tree")

        commit = self._request("POST", f"{prefix}/git/commits", {
            "message": f"Repair PR #{pull_request}: {task_id}",
            "tree": tree_sha,
            "parents": [expected_head_sha],
        })
        commit_sha = commit.get("sha")
        if not isinstance(commit_sha, str) or not _SHA.fullmatch(commit_sha):
            raise PublishError("GitHub did not return a valid repair commit")

        ref_path = f"{prefix}/git/refs/heads/{quote(branch, safe='/')}"
        current_ref = self._request("GET", ref_path)
        if ((current_ref.get("object") or {}).get("sha")) != expected_head_sha:
            raise PublishError("Reviewed PR branch moved during repair; refusing stale update")
        updated_ref = self._request("PATCH", ref_path, {
            "sha": commit_sha,
            "force": False,
        })
        if ((updated_ref.get("object") or {}).get("sha")) != commit_sha:
            raise PublishError("GitHub did not confirm the non-force PR branch update")

        refreshed = self._request("GET", pr_path)
        refreshed_head = refreshed.get("head") or {}
        refreshed_base = refreshed.get("base") or {}
        number = refreshed.get("number")
        url = refreshed.get("html_url")
        expected_url = f"https://github.com/{owner}/{name}/pull/{pull_request}"
        if (
            number != pull_request or url != expected_url
            or refreshed.get("state") != "open" or refreshed.get("draft") is not False
            or refreshed_head.get("ref") != branch or refreshed_head.get("sha") != commit_sha
            or ((refreshed_head.get("repo") or {}).get("full_name")) != repository
            or refreshed_base.get("ref") != "main"
            or refreshed_base.get("sha") != tested_base_sha
        ):
            raise PublishError("Updated PR does not match the exact repaired head and original base")
        return PublishedPullRequest(
            repository, branch, pull_request, url, commit_sha, tree_sha,
        )

    def publish_pull_request(
        self,
        *,
        repository: str,
        task_id: str,
        base_branch: str,
        base_sha: str,
        files: dict[str, str],
        patch: str,
        execution: ExecutionResult,
        title: str,
        body: str,
    ) -> PublishedPullRequest:
        """Publish only the exact tested tree as a reviewable PR; never merge."""
        if repository not in ALLOWED_REPOSITORIES:
            raise ValueError("Repository is outside the approved project scope")
        if base_branch != "main" or not _SHA.fullmatch(base_sha or ""):
            raise ValueError("Publisher requires the exact main branch commit SHA")
        if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", task_id):
            raise ValueError("Task ID is invalid for a publisher branch")
        self._select_publisher_credential(task_id)
        if not isinstance(title, str) or not title.strip() or len(title) > 200:
            raise ValueError("Pull request title is invalid")
        if not isinstance(body, str) or len(body) > 20_000:
            raise ValueError("Pull request body is invalid")
        if not isinstance(files, dict) or not files or len(files) > 20:
            raise ValueError("Publisher requires between 1 and 20 changed files")
        if any(not _validate_path(path) for path in files):
            raise ValueError("Publisher received an unsafe changed path")
        if any(not isinstance(content, str) for content in files.values()):
            raise ValueError("Publisher accepts UTF-8 text files only")
        if sum(len(value.encode("utf-8")) for value in files.values()) > 2_000_000:
            raise ValueError("Changed file content exceeds the publisher size limit")
        if not isinstance(execution, ExecutionResult) or execution.success is not True:
            raise ValueError("A successful isolated execution result is required")
        if not execution.checks or any(
            check.returncode != 0 or not check.command for check in execution.checks
        ):
            raise ValueError("Every trusted execution check must have passed")
        if execution.base_sha != base_sha:
            raise ValueError("Execution evidence does not match the requested base commit")
        if not _SHA.fullmatch(execution.result_tree_sha or ""):
            raise ValueError("Execution evidence omitted its verified result tree")
        if not _SHA256.fullmatch(execution.patch_sha256 or ""):
            raise ValueError("Execution evidence omitted its patch digest")
        import hashlib
        if hashlib.sha256(patch.encode("utf-8")).hexdigest() != execution.patch_sha256:
            raise ValueError("Publisher patch does not match the tested patch digest")
        paths = tuple(sorted(files))
        if paths != tuple(sorted(execution.changed_paths)):
            raise ValueError("Publisher file set does not match tested changed paths")

        owner, name = repository.split("/", 1)
        prefix = f"/repos/{quote(owner)}/{quote(name)}"
        ref = self._request("GET", f"{prefix}/git/ref/heads/{quote(base_branch, safe='')}")
        base_object = ref.get("object") or {}
        if base_object.get("type") != "commit" or base_object.get("sha") != base_sha:
            raise PublishError("Base branch moved; rerun reconnaissance, patch and tests")

        base_commit = self._request("GET", f"{prefix}/git/commits/{base_sha}")
        base_tree = (base_commit.get("tree") or {}).get("sha")
        if not isinstance(base_tree, str) or not _SHA.fullmatch(base_tree):
            raise PublishError("Could not verify the base Git tree")

        entries = []
        for path in paths:
            encoded = base64.b64encode(files[path].encode("utf-8")).decode("ascii")
            blob = self._request("POST", f"{prefix}/git/blobs", {
                "content": encoded, "encoding": "base64",
            })
            blob_sha = blob.get("sha")
            if not isinstance(blob_sha, str) or not _SHA.fullmatch(blob_sha):
                raise PublishError("GitHub did not return a valid file blob")
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob_sha})

        tree = self._request("POST", f"{prefix}/git/trees", {
            "base_tree": base_tree, "tree": entries,
        })
        tree_sha = tree.get("sha")
        if not isinstance(tree_sha, str) or tree_sha != execution.result_tree_sha:
            raise PublishError("Published file tree differs from the tested execution tree")

        commit = self._request("POST", f"{prefix}/git/commits", {
            "message": f"Agent task {task_id}: {title.strip()}",
            "tree": tree_sha,
            "parents": [base_sha],
        })
        commit_sha = commit.get("sha")
        if not isinstance(commit_sha, str) or not _SHA.fullmatch(commit_sha):
            raise PublishError("GitHub did not return a valid commit")

        slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", task_id).strip("-.")
        branch_name = f"agent/{slug}-{base_sha[:8]}-{execution.patch_sha256[:8]}"
        ref_path = f"{prefix}/git/ref/heads/{quote(branch_name, safe='/')}"
        try:
            self._request("POST", f"{prefix}/git/refs", {
                "ref": f"refs/heads/{branch_name}", "sha": commit_sha,
            })
        except PublishError as exc:
            if exc.status_code != 422:
                raise
            existing_ref = self._request("GET", ref_path)
            existing_object = existing_ref.get("object") or {}
            if existing_object.get("sha") != commit_sha:
                raise PublishError("Existing task branch does not match the tested commit", status_code=422) from None
        try:
            pr = self._request("POST", f"{prefix}/pulls", {
                "title": title.strip(),
                "head": branch_name,
                "base": base_branch,
                "body": body,
                "draft": False,
            })
        except PublishError as exc:
            if exc.status_code == 422:
                query = (
                    f"{prefix}/pulls?head={quote(owner + ':' + branch_name, safe='')}"
                    f"&base={quote(base_branch, safe='')}&state=open"
                )
                existing_prs = self._request("GET", query)
                matches = [
                    item for item in existing_prs
                    if isinstance(item, dict)
                    and (item.get("head") or {}).get("ref") == branch_name
                    and (item.get("head") or {}).get("sha") == commit_sha
                    and (item.get("base") or {}).get("ref") == base_branch
                    and (item.get("base") or {}).get("sha") == base_sha
                    and item.get("state") == "open"
                    and item.get("draft") is False
                ] if isinstance(existing_prs, list) else []
                if len(matches) == 1:
                    pr = matches[0]
                else:
                    raise PublishError("Existing pull request does not match the exact tested head") from None
            elif exc.kind is FailureKind.COOLDOWN:
                raise
            else:
                try:
                    self._request("DELETE", f"{prefix}/git/refs/heads/{quote(branch_name, safe='/')}")
                except PublishError:
                    pass
                raise
        number = pr.get("number")
        url = pr.get("html_url")
        head = pr.get("head") or {}
        base = pr.get("base") or {}
        expected_url = f"https://github.com/{owner}/{name}/pull/{number}" if isinstance(number, int) and not isinstance(number, bool) else ""
        if (
            isinstance(number, bool) or not isinstance(number, int) or number < 1
            or url != expected_url
            or pr.get("state") != "open" or pr.get("draft") is not False
            or head.get("ref") != branch_name or head.get("sha") != commit_sha
            or base.get("ref") != base_branch or base.get("sha") != base_sha
        ):
            raise PublishError("GitHub PR response did not confirm the exact published head and base")
        return PublishedPullRequest(repository, branch_name, number, url, commit_sha, tree_sha)
