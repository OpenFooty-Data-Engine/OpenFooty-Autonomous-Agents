"""GitHub Contents API adapter for the private, durable task ledger.

Writes are compare-and-swap updates: every save must present the exact blob SHA
returned by the preceding load. A 409/422 is surfaced as a conflict and is never
silently retried or overwritten. Production callers must also serialize ledger
writers with a repository-wide GitHub Actions concurrency group.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from openfooty_agents.coordinator.ledger import (
    LedgerSnapshot,
    decode_snapshot,
    encode_snapshot,
)

DEFAULT_REPOSITORY = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
DEFAULT_BRANCH = "agent-ledger"
DEFAULT_PATH = "state/task-ledger.json"
API_ROOT = "https://api.github.com"


class LedgerStoreError(RuntimeError):
    """Base class for safe ledger storage failures."""


class LedgerConflictError(LedgerStoreError):
    """The stored ledger changed since the caller loaded it."""


class LedgerAccessError(LedgerStoreError):
    """GitHub rejected ledger access due to authentication or permissions."""


class LedgerTransportError(LedgerStoreError):
    """GitHub could not be reached or returned an unexpected response."""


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

    def _request(self, method: str, body: dict | None = None) -> dict:
        owner, name = self.repository.split("/", 1)
        endpoint = (
            f"{API_ROOT}/repos/{quote(owner)}/{quote(name)}/contents/"
            f"{quote(self.path, safe='/')}"
        )
        if method == "GET":
            endpoint += f"?ref={quote(self.branch, safe='')}"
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
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            if exc.code in (409, 422):
                raise LedgerConflictError(
                    "Ledger compare-and-swap conflict; reload before attempting another save"
                ) from None
            if exc.code in (401, 403, 404):
                raise LedgerAccessError(
                    f"GitHub denied ledger access (HTTP {exc.code}); check token and branch permissions"
                ) from None
            raise LedgerTransportError(
                f"GitHub ledger request failed (HTTP {exc.code})"
            ) from None
        except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise LedgerTransportError(
                f"GitHub ledger request failed ({type(exc).__name__})"
            ) from None
        if not isinstance(payload, dict):
            raise LedgerTransportError("GitHub returned a malformed ledger response")
        return payload

    def load(self) -> LedgerVersion:
        payload = self._request("GET")
        if payload.get("type") != "file" or not isinstance(payload.get("content"), str):
            raise LedgerTransportError("Ledger path is not a regular file")
        try:
            raw = base64.b64decode(payload["content"], validate=False).decode("utf-8")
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
