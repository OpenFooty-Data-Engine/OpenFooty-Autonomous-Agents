"""Shared provenance checks for trusted control-plane reconciliation jobs."""
from __future__ import annotations

import base64
import binascii
import re
from urllib.parse import urlparse

# Workflows that deliberately check out `main` and run with production
# credentials. GitHub attaches their check suites to the pull request head SHA
# through event wiring, so a green tick appears on the PR even though the job
# never executed the PR's code. Those statuses are reported for visibility but
# can never be evidence about a change under review.
PRODUCTION_LANE_WORKFLOWS = frozenset({
    ".github/workflows/agent-eligible-auto-merge.yml",
    ".github/workflows/agent-health-monitor.yml",
    ".github/workflows/auditor-repair-execution.yml",
    ".github/workflows/auditor-review-reconciliation.yml",
    ".github/workflows/coordinator-cycle.yml",
    ".github/workflows/guarded-merge-gate.yml",
    ".github/workflows/independent-review-dispatch.yml",
    ".github/workflows/merge-reconciliation.yml",
})

_WORKFLOW_PATH = re.compile(r"\.github/workflows/[A-Za-z0-9._-]+\.ya?ml")
# A checkout that resolves to a branch instead of the reviewed commit. Matches a
# literal trusted branch or a base-ref expression.
_PINNED_REF = re.compile(
    r"^\s*ref:\s*['\"]?(?:refs/heads/)?(?:main|master)['\"]?\s*$"
    r"|^\s*ref:\s*['\"]?\$\{\{\s*github\.(?:base_ref|event\.pull_request\.base\.[a-z_]+)",
    re.MULTILINE,
)


def pins_trusted_ref(text: str) -> bool:
    """True when workflow text checks out a branch instead of the run's commit."""
    return bool(_PINNED_REF.search(text))


def _checkout_targets_other_ref(api, prefix: str, path: str, sha: str) -> bool:
    """True when the workflow pins its checkout away from the run's commit.

    Unreadable provenance counts as pinned: a check the gate cannot prove
    executed the reviewed commit must never be accepted as evidence.
    """
    try:
        payload = api.get(f"{prefix}/contents/{path}?ref={sha}")
        text = base64.b64decode(payload["content"]).decode("utf-8", "replace")
    except (RuntimeError, KeyError, TypeError, ValueError, binascii.Error):
        return True
    return pins_trusted_ref(text)


def is_non_validating_check(api, prefix: str, check: dict) -> bool:
    """Identify a check produced by a workflow that cannot validate the head.

    Provenance comes only from GitHub: the check's HTTPS details URL must point
    into this exact repository, and the referenced run must be either an
    allowlisted production-lane workflow or a workflow whose checkout resolves
    to a branch instead of the commit the run executed. Reading the workflow
    file at that commit keeps the gate independent of the repository's own
    tests, which a pull request can rewrite in the same change.

    Anything unverifiable is treated as non-validating, so it cannot be counted
    as evidence; the resulting missing check fails the merge closed. Callers
    must retain the complete raw inventory separately for audit.
    """
    if not isinstance(check, dict):
        return False
    details_url = check.get("details_url", "")
    if not isinstance(details_url, str):
        return False
    parsed = urlparse(details_url)
    if parsed.scheme != "https" or parsed.netloc != "github.com":
        return False
    parts = prefix.strip("/").split("/")
    if len(parts) != 3 or parts[0] != "repos":
        return False
    expected_prefix = f"/{parts[1]}/{parts[2]}/actions/runs/"
    if not parsed.path.startswith(expected_prefix):
        return False
    run_id = parsed.path[len(expected_prefix):].split("/", 1)[0]
    if not run_id.isdigit():
        return False
    try:
        run = api.get(f"{prefix}/actions/runs/{run_id}")
    except RuntimeError:
        # GitHubAPI raises RuntimeError for HTTP, transport and JSON failures.
        return True
    if not isinstance(run, dict):
        return True
    path = run.get("path")
    if not isinstance(path, str):
        return True
    if path in PRODUCTION_LANE_WORKFLOWS:
        return True
    if not _WORKFLOW_PATH.fullmatch(path):
        return False
    sha = run.get("head_sha")
    if not isinstance(sha, str) or not sha:
        return True
    return _checkout_targets_other_ref(api, prefix, path, sha)


def latest_gating_checks(api, prefix: str, raw_checks: object) -> dict[str, dict]:
    """Return the newest check per name that is allowed to gate a merge."""
    if not isinstance(raw_checks, list):
        return {}
    latest: dict[str, dict] = {}
    for item in sorted(
        (
            item for item in raw_checks
            if isinstance(item, dict) and not is_non_validating_check(api, prefix, item)
        ),
        key=lambda item: (
            item.get("completed_at") or item.get("started_at") or item.get("created_at") or ""
        ),
        reverse=True,
    ):
        latest.setdefault(item.get("name", ""), item)
    return latest
