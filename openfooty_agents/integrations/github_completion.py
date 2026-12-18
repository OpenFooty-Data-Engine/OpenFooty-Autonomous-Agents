"""Read-only GitHub evidence collector for exact-PR completion and repair gates."""
from __future__ import annotations

import hashlib
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from openfooty_agents.contracts.role_contract import is_allowed_repository
from openfooty_agents.coordinator.github_checks import latest_gating_checks
from openfooty_agents.coordinator.github_evidence import (
    MALFORMED_REVIEW_REASON, latest_check_runs, latest_review_by_login,
)
from openfooty_agents.coordinator.completion import (
    CheckEvidence,
    CompletionEvidence,
    IndependentReview,
    ReviewFinding,
    StaleReviewCheckpointError,
)

_API_ROOT = "https://api.github.com"
_SHA = re.compile(r"^[0-9a-f]{40}$")

_REVIEW_FINDING_LINE = re.compile(
    r"^\s*-\s*\[(?:critical|high|medium|low)\]\s+"
    r"([A-Za-z0-9_./-]+)(?::[0-9]+)?\s+[—–-]\s+(.+?)\s*$",
    re.IGNORECASE,
)


def _structured_review_body_findings(review: dict, reviewer: str, head: str) -> tuple[ReviewFinding, ...]:
    """Extract only explicit severity/path findings from a trusted exact-head review body.

    Free-form review prose is never promoted into executable task instructions.
    Every extracted path is subsequently checked against the repository access
    profile by the repair-task builder.
    """
    body = review.get("body")
    review_id = review.get("id")
    if not isinstance(body, str) or not isinstance(review_id, int):
        return ()
    findings = []
    for line_number, line in enumerate(body.splitlines(), start=1):
        match = _REVIEW_FINDING_LINE.fullmatch(line)
        if match is None:
            continue
        path, detail = match.groups()
        if not path or not detail.strip():
            continue
        findings.append(ReviewFinding(
            finding_id=f"review-{review_id}-{line_number}",
            reviewer_id=reviewer,
            reviewed_sha=head,
            path=path,
            body=detail.strip()[:2000],
        ))
        if len(findings) >= 50:
            break
    return tuple(findings)


def _latest_check_runs(items: object) -> tuple[dict, ...]:
    """Keep the newest run per check name using the shared selection rule."""
    if not isinstance(items, list):
        return ()
    return tuple(latest_check_runs(items).values())


class _ProvenanceReader:
    """Minimal read-only protocol required by latest_gating_checks."""

    def __init__(self, reader: "GitHubCompletionEvidenceReader"):
        self._reader = reader

    def get(self, path: str):
        return self._reader._request(path)


class CompletionReadError(RuntimeError):
    """A safe, non-secret failure while collecting GitHub completion evidence."""


class GitHubCompletionEvidenceReader:
    """Collect PR, tree, check-run, review and inline-finding evidence read-only."""

    def __init__(
        self,
        token: str,
        *,
        timeout_seconds: int = 20,
        governor=None,
        identity_label: str = "merge",
    ) -> None:
        if not isinstance(token, str) or not token.strip():
            raise ValueError("A read-only GitHub token is required")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or timeout_seconds < 1:
            raise ValueError("Timeout must be a positive integer")
        if not isinstance(identity_label, str) or not identity_label.strip():
            raise ValueError("A non-empty identity label is required")
        self._token = token.strip()
        self._timeout = timeout_seconds
        # A governor makes repeated reads of the same evidence free and counts
        # them against the cycle budget. Without one the reader is unmetered,
        # which is only acceptable for offline tests.
        self._governor = governor
        self._identity = identity_label.strip()

    def _request(self, path: str):
        url = f"{_API_ROOT}{path}"
        if self._governor is not None:
            found, cached = self._governor.lookup(self._identity, url)
            if found:
                return cached[0]
            try:
                self._governor.reserve(self._identity)
            except RuntimeError as exc:
                raise CompletionReadError(f"GitHub evidence request deferred ({exc})") from None
        request = Request(
            url,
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
                if self._governor is not None:
                    self._governor.observe_headers(self._identity, response.headers)
                    self._governor.store(self._identity, url, result, response.headers)
        except HTTPError as exc:
            if self._governor is not None:
                headers = exc.headers or {}
                self._governor.observe_headers(self._identity, headers)
                if exc.code == 429 or str(headers.get("X-RateLimit-Remaining", "")).strip() == "0":
                    self._governor.record_rate_limit(self._identity, headers)
            raise CompletionReadError(f"GitHub evidence request failed (HTTP {exc.code})") from None
        except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise CompletionReadError(f"GitHub evidence request failed ({type(exc).__name__})") from None
        return result

    def _paginated_list(self, path: str, *, label: str) -> list[dict]:
        results = []
        for page in range(1, 11):
            payload = self._request(f"{path}?per_page=100&page={page}")
            if not isinstance(payload, list):
                raise CompletionReadError(f"GitHub returned malformed {label} evidence")
            results.extend(item for item in payload if isinstance(item, dict))
            if len(payload) < 100:
                return results
        raise CompletionReadError(f"{label.capitalize()} evidence exceeds the bounded pagination limit")

    def merge_state(self, *, repository: str, pull_request: int) -> str:
        """Report "merged", "closed" or "open" without reading completion evidence.

        Reconciliation needs one fact when a checkpoint can no longer be proven:
        whether the pull request is already merged. That decides between a
        terminal record and one a human can still act on.
        """
        if not is_allowed_repository(repository):
            raise ValueError("Repository is outside the approved project scope")
        if isinstance(pull_request, bool) or not isinstance(pull_request, int) or pull_request < 1:
            raise ValueError("Pull request number must be positive")
        owner, name = repository.split("/", 1)
        pr = self._request(f"/repos/{quote(owner)}/{quote(name)}/pulls/{pull_request}")
        if not isinstance(pr, dict):
            raise CompletionReadError("GitHub returned a malformed pull request response")
        state = pr.get("state")
        if state == "closed":
            return "merged" if pr.get("merged") is True else "closed"
        if state == "open":
            return "open"
        raise CompletionReadError("GitHub pull request response omitted a known state")

    def checks_incomplete(
        self, *, repository: str, pull_request: int, head_sha: str,
        required_checks: tuple[str, ...],
    ) -> bool:
        """Report whether a recorded head still has unfinished required checks.

        One request replaces a full evidence read while the answer is yes: a
        record cannot settle until every required check completes successfully.
        """
        if not is_allowed_repository(repository):
            raise ValueError("Repository is outside the approved project scope")
        if isinstance(pull_request, bool) or not isinstance(pull_request, int) or pull_request < 1:
            raise ValueError("Pull request number must be positive")
        if not _SHA.fullmatch(head_sha or ""):
            raise ValueError("Head SHA must be a full Git object ID")
        if not required_checks:
            raise ValueError("Required check names must be non-empty")
        owner, name = repository.split("/", 1)
        payload = self._request(
            f"/repos/{quote(owner)}/{quote(name)}/commits/{head_sha}/check-runs?per_page=100",
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("check_runs"), list):
            raise CompletionReadError("GitHub returned malformed check-run evidence")
        by_name = latest_gating_checks(
            _ProvenanceReader(self),
            f"/repos/{quote(owner)}/{quote(name)}", payload["check_runs"],
        )
        for required in required_checks:
            run = by_name.get(required)
            if run is None:
                return True
            if run.get("status") != "completed":
                return True
        return False

    def verdict_digest(
        self, *, repository: str, pull_request: int,
    ) -> str | None:
        """Fingerprint everything that could change a settlement verdict.

        Two reads replace the full evidence read while nothing has moved: the
        pull request itself (state, head, ``updated_at``, which GitHub bumps for
        new reviews and comments) and the check runs on that head (whose
        conclusions change on a rerun without touching the pull request).
        Returns None when the answer cannot be trusted, and the caller then
        falls back to a full read.
        """
        if not is_allowed_repository(repository):
            raise ValueError("Repository is outside the approved project scope")
        if isinstance(pull_request, bool) or not isinstance(pull_request, int) or pull_request < 1:
            raise ValueError("Pull request number must be positive")
        owner, name = repository.split("/", 1)
        pull = self._request(f"/repos/{quote(owner)}/{quote(name)}/pulls/{pull_request}")
        if not isinstance(pull, dict):
            return None
        head = (pull.get("head") or {}).get("sha")
        if not isinstance(head, str) or not _SHA.fullmatch(head):
            return None
        payload = self._request(
            f"/repos/{quote(owner)}/{quote(name)}/commits/{head}/check-runs?per_page=100",
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("check_runs"), list):
            return None
        runs = sorted(
            (str(item.get("name", "")), str(item.get("status", "")),
             str(item.get("conclusion") or ""))
            for item in payload["check_runs"] if isinstance(item, dict)
        )
        fingerprint = json.dumps({
            "state": pull.get("state"),
            "head": head,
            "updated_at": pull.get("updated_at"),
            "merged_at": pull.get("merged_at"),
            "checks": runs,
        }, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()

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
        """Fetch current evidence; decisions and findings bind to the exact PR head."""
        if not is_allowed_repository(repository):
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
        live_base = ((pr.get("base") or {}).get("sha"))
        pr_state = pr.get("state")
        merged = pr.get("merged") is True
        # For an open PR, GitHub's base.sha must still match the tested base:
        # a branch update invalidates the checkpoint. Once merged, base.sha
        # tracks the moving target branch and is no longer historical evidence.
        # In both lifecycle states, the immutable PR head commit parent below
        # must equal tested_base_sha.
        if pr_state == "open" and not merged:
            if not isinstance(live_base, str) or not _SHA.fullmatch(live_base) or live_base != tested_base_sha:
                raise StaleReviewCheckpointError("PR base branch does not match the tested review checkpoint")
        elif pr_state == "closed" and merged:
            if not isinstance(live_base, str) or not _SHA.fullmatch(live_base):
                raise CompletionReadError("GitHub merged PR response omitted a valid base SHA")
        else:
            if not isinstance(live_base, str) or not _SHA.fullmatch(live_base):
                raise CompletionReadError("GitHub PR response omitted a valid base SHA")

        commit = self._request(f"{prefix}/git/commits/{head}")
        tree_sha = ((commit.get("tree") or {}).get("sha"))
        if not isinstance(tree_sha, str) or not _SHA.fullmatch(tree_sha):
            raise CompletionReadError("GitHub PR commit omitted its tree SHA")

        # A PR may contain multiple commits, so the final head's immediate
        # parent is not necessarily the tested base. GitHub's compare endpoint
        # proves that the checkpoint base is the exact merge-base ancestor of
        # the immutable head, without assuming a one-commit PR.
        comparison = self._request(
            f"{prefix}/compare/{tested_base_sha}...{head}",
        )
        merge_base_sha = (
            (comparison.get("merge_base_commit") or {}).get("sha")
            if isinstance(comparison, dict) else None
        )
        if merge_base_sha != tested_base_sha or comparison.get("status") != "ahead":
            raise StaleReviewCheckpointError(
                "PR head is not ahead of the exact tested base commit",
            )

        checks_payload = self._request(f"{prefix}/commits/{head}/check-runs?per_page=100")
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
            for item in latest_gating_checks(
                _ProvenanceReader(self), prefix, checks_payload["check_runs"],
            ).values()
        )

        reviews = self._paginated_list(
            f"{prefix}/pulls/{pull_request}/reviews", label="review",
        )
        # Both gates select only reviews submitted against this exact head. A
        # review of a superseded commit says nothing about the current code.
        exact_head_reviews = (
            item for item in reviews
            if isinstance(item, dict) and item.get("commit_id") == head
        )
        latest_by_user = latest_review_by_login(exact_head_reviews)
        malformed_reviews = latest_by_user.malformed
        changes_requested = [
            item for item in latest_by_user.values()
            if item.get("state") == "CHANGES_REQUESTED"
        ]
        trusted_approvals = [
            item for login, item in latest_by_user.items()
            if login in auditor_logins and login != author
            and item.get("state") == "APPROVED"
        ]
        # Any latest reviewer still requesting changes blocks settlement, even
        # when another auditor approved the same head. The merge gate applies
        # the same rule, so completion must not settle a PR the merge gate would
        # refuse.
        selected_review = max(
            changes_requested or trusted_approvals,
            key=lambda item: item.get("submitted_at") or "",
            default=None,
        )
        review = IndependentReview("", "", "", "")
        review_decision = "malformed" if malformed_reviews else ""
        review_error = MALFORMED_REVIEW_REASON if malformed_reviews else ""
        review_reviewer = review_sha = ""
        findings: tuple[ReviewFinding, ...] = ()
        if selected_review:
            review_reviewer = (selected_review.get("user") or {}).get("login", "")
            # exact_head_reviews already filtered on this, so the SHA is
            # recorded from the same predicate the merge gate uses.
            review_sha = str(selected_review.get("commit_id") or "")
            state = selected_review.get("state")
            review_decision = "changes_requested" if state == "CHANGES_REQUESTED" else "approved"
            trusted_reviewer = (
                review_reviewer in auditor_logins and review_reviewer != author
            )
            if state == "APPROVED":
                review = IndependentReview(review_reviewer, "auditor", review_sha, "approved")
            else:
                review = IndependentReview(
                    review_reviewer,
                    "auditor" if trusted_reviewer else "reviewer",
                    review_sha, "changes_requested",
                )
            # An untrusted change request still blocks settlement, but it
            # cannot feed the repair loop. Only a trusted exact-head reviewer
            # may supply actionable findings.
            if state == "CHANGES_REQUESTED" and trusted_reviewer:
                review_comments = self._paginated_list(
                    f"{prefix}/pulls/{pull_request}/comments", label="inline review comment",
                )
                findings = tuple(
                    ReviewFinding(
                        finding_id=str(comment.get("id")),
                        reviewer_id=review_reviewer,
                        reviewed_sha=head,
                        path=str(comment.get("path") or ""),
                        body=str(comment.get("body") or "").strip()[:2000],
                    )
                    for comment in review_comments
                    if comment.get("pull_request_review_id") == selected_review.get("id")
                    and comment.get("user", {}).get("login") == review_reviewer
                    and comment.get("commit_id") == head
                    and isinstance(comment.get("id"), int)
                    and isinstance(comment.get("path"), str)
                    and isinstance(comment.get("body"), str)
                    and comment.get("body", "").strip()
                )
                if not findings:
                    findings = _structured_review_body_findings(
                        selected_review, review_reviewer, head,
                    )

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
            review_decision=review_decision,
            review_reviewer_id=review_reviewer,
            review_reviewed_sha=review_sha,
            review_findings=findings,
            review_error=review_error,
            pr_head_branch=str((pr.get("head") or {}).get("ref") or ""),
            pr_head_repository=str(((pr.get("head") or {}).get("repo") or {}).get("full_name") or ""),
        )
