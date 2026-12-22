"""GitHub Contents API adapter for the private, durable task ledger.

Writes are compare-and-swap updates: every save must present the exact blob SHA
returned by the preceding load. A 409 is surfaced as a compare-and-swap conflict; 422 validation errors are
not retried as conflicts, and rate limits are deferred safely. Concurrent production mutations use mutate_snapshot() to
reload and revalidate leases, task state and path locks before bounded retries. Transient 5xx responses and
connection failures are retried up to three times; the compare-and-swap check protects a retried write.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
import time

from openfooty_agents.coordinator.github_request_governor import GitHubRequestGovernor
from openfooty_agents.coordinator.ledger import (
    LedgerAccessError,
    LedgerConflictError,
    LedgerSnapshot,
    LedgerStoreError,
    LedgerTransportError,
    decode_snapshot,
    encode_snapshot,
)

DEFAULT_REPOSITORY = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
DEFAULT_BRANCH = "agent-ledger"
DEFAULT_PATH = "state/task-ledger.json"
API_ROOT = "https://api.github.com"
TRANSIENT_ATTEMPTS = 3
TRANSIENT_BACKOFF_SECONDS = 0.5


class LedgerRateLimitError(LedgerTransportError):
    """GitHub temporarily rate-limited a ledger request."""

    def __init__(self, retry_after_seconds: float) -> None:
        super().__init__("GitHub temporarily rate-limited the task ledger")
        self.retry_after_seconds = max(0.0, float(retry_after_seconds))


@dataclass(frozen=True)
class LedgerVersion:
    snapshot: LedgerSnapshot
    blob_sha: str
    commit_sha: str | None
    branch: str = DEFAULT_BRANCH
    path: str = DEFAULT_PATH


class GitHubContentsLedgerStore:
    """CAS-backed ledger store for one private central repository."""

    def __init__(
        self,
        token: str | None = None,
        repository: str = DEFAULT_REPOSITORY,
        branch: str = DEFAULT_BRANCH,
        path: str = DEFAULT_PATH,
        timeout_seconds: int = 20,
        governor: GitHubRequestGovernor | None = None,
        identity_label: str = "ledger",
    ) -> None:
        if repository != DEFAULT_REPOSITORY:
            raise ValueError("Ledger writes are restricted to the private central repository")
        if not isinstance(branch, str) or not branch.strip() or "/" in branch:
            raise ValueError("A valid ledger branch is required")
        if (
            not isinstance(path, str) or not path.strip()
            or path.startswith("/") or ".." in path.split("/")
        ):
            raise ValueError("Ledger path must be a safe repository-relative path")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or timeout_seconds < 1:
            raise ValueError("Timeout must be a positive integer")
        self.token = (token or os.environ.get("GITHUB_TOKEN", "")).strip()
        if not self.token:
            raise ValueError("GITHUB_TOKEN is required")
        self.repository = repository
        self.branch = branch
        self.path = path
        self.timeout_seconds = timeout_seconds
        if not isinstance(identity_label, str) or not identity_label.strip():
            raise ValueError("A non-empty ledger API identity label is required")
        self.governor = governor or GitHubRequestGovernor()
        self.identity_label = identity_label.strip()

    def _request(self, method: str, body: dict | None = None, endpoint: str | None = None) -> dict:
        owner, name = self.repository.split("/", 1)
        if endpoint is None:
            endpoint = (
                f"{API_ROOT}/repos/{quote(owner)}/{quote(name)}/contents/"
                f"{quote(self.path, safe='/')}"
            )
            if method == "GET":
                endpoint += f"?ref={quote(self.branch, safe='')}"
        # Ledger and cooldown documents are mutable across concurrent
        # workflow runs; never serve them from the evidence-response cache.
        if method != "GET":
            self.governor.invalidate()
        self.governor.reserve(self.identity_label)
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "OpenFooty-Private-Agent-Ledger",
        }
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        request = Request(endpoint, data=data, method=method, headers=headers)
        for attempt in range(TRANSIENT_ATTEMPTS):
            try:
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                    self.governor.observe_headers(self.identity_label, response.headers)
                break
            except HTTPError as exc:
                if exc.code >= 500 and attempt + 1 < TRANSIENT_ATTEMPTS:
                    time.sleep(TRANSIENT_BACKOFF_SECONDS * (2 ** attempt))
                    continue
                if exc.code == 409:
                    raise LedgerConflictError(
                        "Ledger compare-and-swap conflict; reload before attempting another save"
                    ) from None
                if exc.code in (403, 429):
                    headers = exc.headers
                    self.governor.observe_headers(self.identity_label, headers)
                    retry_header = headers.get("Retry-After") if headers is not None else None
                    remaining = headers.get("X-RateLimit-Remaining") if headers is not None else None
                    reset = headers.get("X-RateLimit-Reset") if headers is not None else None
                    body = ""
                    try:
                        body = exc.read(2048).decode("utf-8", errors="replace").lower()
                    except (OSError, AttributeError):
                        pass
                    rate_limited = exc.code == 429 or remaining == "0" or (
                        "secondary rate limit" in body or "rate limit exceeded" in body
                    )
                    if rate_limited:
                        self.governor.record_rate_limit(self.identity_label, headers)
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
                        raise LedgerRateLimitError(60.0 if delay is None else delay) from None
                if exc.code in (401, 403, 404):
                    raise LedgerAccessError(
                        f"GitHub denied ledger access (HTTP {exc.code}); check token and branch permissions"
                    ) from None
                if exc.code == 422:
                    raise LedgerStoreError("GitHub rejected the ledger update (HTTP 422)") from None
                raise LedgerTransportError(
                    f"GitHub ledger request failed (HTTP {exc.code})"
                ) from None
            except (URLError, TimeoutError) as exc:
                if attempt + 1 < TRANSIENT_ATTEMPTS:
                    time.sleep(TRANSIENT_BACKOFF_SECONDS * (2 ** attempt))
                    continue
                raise LedgerTransportError(
                    f"GitHub ledger request failed ({type(exc).__name__})"
                ) from None
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise LedgerTransportError(
                    f"GitHub ledger request failed ({type(exc).__name__})"
                ) from None
        if not isinstance(payload, dict):
            raise LedgerTransportError("GitHub returned a malformed ledger response")
        return payload

    def _blob_content(self, blob_sha: str) -> str:
        """Read a stored blob directly; the contents API omits files over 1 MB."""
        owner, name = self.repository.split("/", 1)
        payload = self._request(
            "GET",
            endpoint=f"{API_ROOT}/repos/{quote(owner)}/{quote(name)}/git/blobs/{quote(blob_sha, safe='')}",
        )
        content = payload.get("content")
        if not isinstance(content, str) or not content:
            raise LedgerTransportError("GitHub omitted the content of a stored ledger blob")
        return content

    def _file_content(self, payload: dict) -> str:
        """Return the file text, falling back to the blob API above 1 MB."""
        content = payload.get("content")
        if not isinstance(content, str):
            raise LedgerTransportError("Ledger path is not a regular file")
        if content:
            return content
        blob_sha = payload.get("sha")
        if not isinstance(blob_sha, str) or not blob_sha:
            raise LedgerTransportError("GitHub response omitted the ledger blob SHA")
        return self._blob_content(blob_sha)

    def load(self) -> LedgerVersion:
        payload = self._request("GET")
        if payload.get("type") != "file":
            raise LedgerTransportError("Ledger path is not a regular file")
        try:
            raw = base64.b64decode(self._file_content(payload), validate=False).decode("utf-8")
            snapshot = decode_snapshot(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise LedgerStoreError("Stored task ledger failed structural validation") from exc
        blob_sha = payload.get("sha")
        commit_sha = (payload.get("commit") or {}).get("sha")
        if not isinstance(blob_sha, str) or not blob_sha:
            raise LedgerTransportError("GitHub response omitted the ledger blob SHA")
        if commit_sha is not None and (not isinstance(commit_sha, str) or not commit_sha):
            raise LedgerTransportError("GitHub response contained an invalid commit SHA")
        return LedgerVersion(snapshot, blob_sha, commit_sha, self.branch, self.path)

    def save(self, snapshot: LedgerSnapshot, expected_blob_sha: str) -> LedgerVersion:
        if not isinstance(expected_blob_sha, str) or not expected_blob_sha.strip():
            raise ValueError("An expected blob SHA from a prior load is required")
        raw = encode_snapshot(snapshot)
        encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
        payload = self._request("PUT", {
            "message": "Update durable OpenFooty agent task ledger",
            "content": encoded,
            "sha": expected_blob_sha,
            "branch": self.branch,
        })
        content = payload.get("content") or {}
        commit = payload.get("commit") or {}
        blob_sha = content.get("sha")
        commit_sha = commit.get("sha")
        if not isinstance(blob_sha, str) or not blob_sha or not isinstance(commit_sha, str) or not commit_sha:
            raise LedgerTransportError("GitHub save response omitted new ledger version identifiers")
        return LedgerVersion(snapshot, blob_sha, commit_sha, self.branch, self.path)


    def load_json_document(self) -> tuple[dict, str | None]:
        """Read a small auxiliary JSON document from this private ledger branch."""
        try:
            payload = self._request("GET")
        except LedgerAccessError as exc:
            if "HTTP 404" in str(exc):
                return {}, None
            raise
        if payload.get("type") != "file":
            raise LedgerTransportError("Auxiliary state path is not a regular file")
        try:
            raw = base64.b64decode(self._file_content(payload), validate=False).decode("utf-8")
            document = json.loads(raw)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError, binascii.Error):
            raise LedgerStoreError("Auxiliary state document failed structural validation") from None
        blob_sha = payload.get("sha")
        if not isinstance(document, dict) or not isinstance(blob_sha, str) or not blob_sha:
            raise LedgerTransportError("Auxiliary state response omitted a valid document or blob SHA")
        return document, blob_sha

    def save_json_document(self, document: dict, expected_blob_sha: str | None) -> str:
        """CAS-write an auxiliary JSON document on the existing private ledger branch."""
        if not isinstance(document, dict):
            raise ValueError("Auxiliary state must be a JSON object")
        raw = json.dumps(document, sort_keys=True, separators=(",", ":"))
        encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
        body = {
            "message": "Update OpenFooty GitHub API cooldown state",
            "content": encoded,
            "branch": self.branch,
        }
        if expected_blob_sha:
            body["sha"] = expected_blob_sha
        payload = self._request("PUT", body)
        blob_sha = (payload.get("content") or {}).get("sha")
        if not isinstance(blob_sha, str) or not blob_sha:
            raise LedgerTransportError("Auxiliary state save omitted the new blob SHA")
        return blob_sha
