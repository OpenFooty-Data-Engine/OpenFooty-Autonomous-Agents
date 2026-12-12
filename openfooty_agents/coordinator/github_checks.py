"""Shared provenance checks for trusted control-plane reconciliation jobs."""
from __future__ import annotations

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


def is_production_lane_check(api, prefix: str, check: dict) -> bool:
    """Identify a check produced by a workflow that runs trusted `main` code.

    Provenance comes only from GitHub: the check's HTTPS details URL must point
    into this exact repository and the referenced run must be an allowlisted
    production-lane workflow. If the lookup fails, the check stays blocking.
    Callers must retain the complete raw inventory separately for audit.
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
        # Returning False keeps the check blocking, which is the safe direction:
        # an unverified provenance can never excuse a check from the gate.
        return False
    return isinstance(run, dict) and run.get("path") in PRODUCTION_LANE_WORKFLOWS


def latest_gating_checks(api, prefix: str, raw_checks: object) -> dict[str, dict]:
    """Return the newest check per name that is allowed to gate a merge."""
    if not isinstance(raw_checks, list):
        return {}
    latest: dict[str, dict] = {}
    for item in sorted(
        (
            item for item in raw_checks
            if isinstance(item, dict) and not is_production_lane_check(api, prefix, item)
        ),
        key=lambda item: (
            item.get("completed_at") or item.get("started_at") or item.get("created_at") or ""
        ),
        reverse=True,
    ):
        latest.setdefault(item.get("name", ""), item)
    return latest
