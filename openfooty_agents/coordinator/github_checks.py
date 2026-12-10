"""Shared provenance checks for trusted control-plane reconciliation jobs."""
from __future__ import annotations

from urllib.parse import urlparse

CONTROL_PLANE_RECONCILIATION_WORKFLOWS = frozenset({
    ".github/workflows/auditor-review-reconciliation.yml",
    ".github/workflows/merge-reconciliation.yml",
})


def is_control_plane_reconciliation_check(api, prefix: str, check: dict) -> bool:
    """Identify only known self-reconciliation jobs, never by name alone.

    The check is excluded only when its HTTPS details URL points into this
    exact repository and GitHub confirms that the run came from an allowlisted
    control-plane workflow. If provenance lookup fails, the check remains
    blocking. Callers should retain the complete raw check inventory separately.
    """
    if not isinstance(check, dict) or check.get("name") != "reconcile":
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
    except Exception:
        return False
    return isinstance(run, dict) and run.get("path") in CONTROL_PLANE_RECONCILIATION_WORKFLOWS
