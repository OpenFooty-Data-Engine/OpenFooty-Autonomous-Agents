"""Read-only GitHub evidence collector for the exact-PR completion gate."""
from __future__ import annotations

import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from openfooty_agents.contracts.role_contract import ALLOWED_REPOSITORIES
from openfooty_agents.coordinator.completion import (
    CheckEvidence,
    CompletionEvidence,
    IndependentReview,
)

_API_ROOT = "https://api.github.com"
_SHA = re.compile(r"^[0-9a-f]{40}$")


class CompletionReadError(RuntimeError):
    """A safe, non-secret failure while collecting GitHub completion evidence."""


class GitHubCompletionEvidenceReader:
    """Collect PR, tree, check-run and review evidence using read-only API access."""

    def __init__(self, token: str, *, timeout_seconds: int = 20) -> None:
        if not isinstance(token, str) or not token.strip():
            raise ValueError("A read-only GitHub token is required")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or timeout_seconds < 1:
            raise ValueError("Timeout must be a positive integer")
        self._token = token.strip()
        self._timeout = timeout_seconds

    def _request(self, path: str):
        request = Request(
            f"{_API_ROOT}{path}",
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "OpenFooty-Completion-Evidence-Reader",
            },
            method="GET",
        )
        try:
            with urlopen(request, timeout=self._timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            raise CompletionReadError(f"GitHub evidence request failed (HTTP {exc.code})") from None
        except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise CompletionReadError(f"GitHub evidence request failed ({type(exc).__name__})") from None
        return result

    def read(
        self,
        *,
        repository: str,
        pull_request: int,
        tested_base_sha: str,
        tested_tree_sha: str,
        required_checks: tuple[str, ...],
        auditor_logins: tuple[str, ...],
        owner_signoff_required: bool = False,
        owner_logins: tuple[str, ...] = (),
    ) -> CompletionEvidence:
        """Fetch current evidence; all review/check decisions bind to PR head SHA."""
        if repository not in ALLOWED_REPOSITORIES:
            raise ValueError("Repository is outside the approved project scope")
        if isinstance(pull_request, bool) or not isinstance(pull_request, int) or pull_request < 1:
            raise ValueError("Pull request number must be positive")
        if not _SHA.fullmatch(tested_base_sha or "") or not _SHA.fullmatch(tested_tree_sha or ""):
            raise ValueError("Tested base and tree SHAs must be full Git object IDs")
        if not required_checks or len(set(required_checks)) != len(required_checks):
            raise ValueError("Required check names must be non-empty and unique")
        if not auditor_logins:
            raise ValueError("At least one trusted auditor login must be configured")

        owner, name = repository.split("/", 1)
        prefix = f"/repos/{quote(owner)}/{quote(name)}"
        pr = self._request(f"{prefix}/pulls/{pull_request}")
        head = ((pr.get("head") or {}).get("sha"))
        author = ((pr.get("user") or {}).get("login"))
        if not isinstance(head, str) or not _SHA.fullmatch(head):
            raise CompletionReadError("GitHub PR response omitted a valid head SHA")
        if not isinstance(author, str) or not author.strip():
            raise CompletionReadError("GitHub PR response omitted its author identity")

        commit = self._request(f"{prefix}/git/commits/{head}")
        tree_sha = ((commit.get("tree") or {}).get("sha"))
        parents = commit.get("parents") or []
        parent_shas = [parent.get("sha") for parent in parents if isinstance(parent, dict)]
        if not isinstance(tree_sha, str) or not _SHA.fullmatch(tree_sha):
            raise CompletionReadError("GitHub PR commit omitted its tree SHA")
        if parent_shas != [tested_base_sha]:
            raise CompletionReadError("PR commit parent does not match the tested base commit")

        checks_payload = self._request(
            f"{prefix}/commits/{head}/check-runs?per_page=100"
        )
        if not isinstance(checks_payload, dict) or not isinstance(checks_payload.get("check_runs"), list):
            raise CompletionReadError("GitHub returned malformed check-run evidence")
        if checks_payload.get("total_count", 0) > len(checks_payload["check_runs"]):
            raise CompletionReadError("Check-run evidence is paginated; refusing an incomplete result")
        checks = tuple(
            CheckEvidence(
                name=str(item.get("name", "")),
                head_sha=str(item.get("head_sha", "")),
                status=str(item.get("status", "")),
                conclusion=str(item.get("conclusion") or ""),
            )
            for item in checks_payload["check_runs"]
            if isinstance(item, dict)
        )

        reviews = []
        page = 1
        while page <= 10:
            payload = self._request(
                f"{prefix}/pulls/{pull_request}/reviews?per_page=100&page={page}"
            )
            if not isinstance(payload, list):
                raise CompletionReadError("GitHub returned malformed pull-request review evidence")
            reviews.extend(item for item in payload if isinstance(item, dict))
            if len(payload) < 100:
                break
            page += 1
        if page > 10 and len(payload) == 100:
            raise CompletionReadError("Review evidence exceeds the bounded pagination limit")

        latest_by_user = {}
        for review in reviews:
            user = (review.get("user") or {}).get("login")
            submitted = review.get("submitted_at") or ""
            if not isinstance(user, str) or not user or review.get("commit_id") != head:
                continue
            previous = latest_by_user.get(user)
            if previous is None or submitted >= (previous.get("submitted_at") or ""):
                latest_by_user[user] = review

        auditor_review = next((
            review for login, review in latest_by_user.items()
            if login in auditor_logins
            and login != author
            and review.get("state") == "APPROVED"
        ), None)
        if auditor_review:
            review_user = (auditor_review.get("user") or {}).get("login", "")
            review = IndependentReview(review_user, "auditor", head, "approved")
        else:
            review = IndependentReview("", "", "", "")

        owner_signed_off = False
        if owner_signoff_required:
            owner_signed_off = any(
                login in owner_logins
                and login != author
                and item.get("state") == "APPROVED"
                for login, item in latest_by_user.items()
            )

        return CompletionEvidence(
            repository=repository,
            pull_request=pull_request,
            pr_state=str(pr.get("state", "")),
            is_draft=bool(pr.get("draft", True)),
            merged=bool(pr.get("merged", False)),
            author_id=author,
            pr_head_sha=head,
            tested_base_sha=tested_base_sha,
            tested_tree_sha=tested_tree_sha,
            published_tree_sha=tree_sha,
            required_checks=required_checks,
            check_runs=checks,
            independent_review=review,
            owner_signoff_required=owner_signoff_required,
            owner_signed_off=owner_signed_off,
        )
