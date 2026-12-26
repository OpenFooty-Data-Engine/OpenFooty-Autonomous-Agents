"""GitHub issue alerts for blocked tasks, exhausted retries and failed cycles."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from openfooty_agents.coordinator.ledger import recover_expired_claims
from openfooty_agents.coordinator.scheduler import TaskStatus, queued_age_seconds
from openfooty_agents.integrations.github_ledger import (
    DEFAULT_REPOSITORY, GitHubContentsLedgerStore,
)

_API_ROOT = "https://api.github.com"
_ALERT_PREFIX = "[Agent Alert]"
_COORDINATOR_RUN_TITLE = f"{_ALERT_PREFIX} Coordinator run "
_COORDINATOR_WORKFLOW = "coordinator-cycle.yml"
_COORDINATOR_RUN_ALERT_BODY = (
    "Resolved: a later production coordinator run succeeded. "
    "This alert records one historical failed run."
)
_FAILURE_CONCLUSIONS = {"failure", "timed_out", "cancelled"}
# Alert publishing is best-effort: both coordinator workers run the monitor at
# the same time, so writes are paced and throttled responses are retried.
_WRITE_RETRY_DELAYS = (0.0, 2.0, 6.0)
_RETRYABLE_STATUS = {403, 429}


@dataclass(frozen=True)
class AgentAlert:
    title: str
    body: str
    key: str


def _safe(value: object, limit: int = 1000) -> str:
    text = str(value or "").replace("`", "'").replace("\r", " ").replace("\n", " ")
    return text[:limit]


def build_task_alerts(snapshot, now: datetime) -> tuple[AgentAlert, ...]:
    """Build alerts from terminal task failures and leases that have expired."""
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Monitor timestamps must be timezone-aware")
    current = now.astimezone(timezone.utc)
    expired_ids = set()
    for claim in snapshot.claims:
        try:
            expires = datetime.fromisoformat(claim.expires_at.replace("Z", "+00:00"))
            if expires.tzinfo is not None and expires.astimezone(timezone.utc) <= current:
                expired_ids.add(claim.task_id)
        except (TypeError, ValueError):
            continue
    recovered = recover_expired_claims(snapshot, current)
    alerts = []
    for task in recovered.tasks:
        if task.task_id in expired_ids:
            state = "expired_lease"
            explanation = "The task lease expired before the worker recorded a terminal result. The next coordinator cycle can recover it."
        elif task.status is TaskStatus.BLOCKED:
            state = "blocked"
            explanation = "The task is blocked and needs operator diagnosis or configuration."
        elif task.status is TaskStatus.FAILED:
            state = "failed"
            explanation = "The task exhausted its bounded retry budget."
        else:
            continue
        key = f"task:{task.task_id}"
        title = f"{_ALERT_PREFIX} Task {_safe(task.task_id, 80)}"
        failure_class = getattr(task, "failure_class", "") or ""
        body = (
            "## Autonomous agent task alert\n\n"
            f"- **Task ID:** `{_safe(task.task_id, 100)}`\n"
            f"- **Target repository:** `{_safe(task.repository, 160)}`\n"
            f"- **Title:** {_safe(task.title, 300)}\n"
            f"- **Agent seat:** `{_safe(task.role, 80)}`\n"
            f"- **State:** `{state}`\n"
            f"- **Attempts:** {task.attempts}/{task.max_attempts}\n"
            f"- **Failure class:** {f'`{_safe(failure_class, 60)}`' if failure_class else 'not recorded (legacy record)'}\n"
            f"- **Last recorded error:** {_safe(task.last_error, 1000) or 'No error detail recorded'}\n\n"
            f"{explanation}\n"
        )
        alerts.append(AgentAlert(title, body, key))
    return tuple(alerts)


def queued_age_report(snapshot, now: datetime) -> dict:
    """Report how long the queue has been waiting, so starvation is visible."""
    ages = [
        age for age in (
            queued_age_seconds(task, now) for task in snapshot.tasks
            if task.status is TaskStatus.QUEUED
        )
        if age is not None
    ]
    return {
        "queued_tasks": sum(1 for task in snapshot.tasks if task.status is TaskStatus.QUEUED),
        "oldest_queued_age_seconds": max(ages) if ages else None,
    }


def build_workflow_alert(event: object) -> AgentAlert | None:
    """Create an alert only for a failed production coordinator workflow run."""
    if not isinstance(event, dict):
        return None
    run = event.get("workflow_run")
    if not isinstance(run, dict):
        return None
    if run.get("name") != "Gated production coordinator cycle":
        return None
    conclusion = run.get("conclusion")
    if conclusion not in _FAILURE_CONCLUSIONS:
        return None
    run_id = run.get("id")
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id < 1:
        return None
    title = f"{_COORDINATOR_RUN_TITLE}{run_id}"
    body = (
        "## Production coordinator workflow failed\n\n"
        f"- **Run ID:** {run_id}\n"
        f"- **Conclusion:** `{_safe(conclusion, 40)}`\n"
        f"- **Event:** `{_safe(run.get('event'), 40)}`\n"
        f"- **Commit:** `{_safe(run.get('head_sha'), 40)}`\n"
        f"- **Run URL:** {_safe(run.get('html_url'), 500)}\n\n"
        "Inspect the failed workflow logs. This alert does not include secrets or raw exception contents.\n"
    )
    return AgentAlert(title, body, f"workflow:{run_id}")


class AlertSinkError(RuntimeError):
    """Alert publication failed with a GitHub HTTP status."""

    def __init__(self, status: int):
        super().__init__(f"Alert issue API failed (HTTP {status})")
        self.status = status


class GitHubIssueAlertSink:
    """Create/update/close central-repository alert issues using issues:write only."""

    def __init__(
        self, token: str, *, timeout_seconds: int = 20,
        write_interval_seconds: float = 0.3,
    ):
        if not isinstance(token, str) or not token.strip():
            raise ValueError("A GitHub issue-alert token is required")
        self.token = token.strip()
        self.timeout = timeout_seconds
        self.write_interval = write_interval_seconds

    def _request(self, method: str, path: str, payload: dict | None = None):
        request = Request(
            f"{_API_ROOT}{path}",
            data=None if payload is None else json.dumps(payload).encode("utf-8"),
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "OpenFooty-Agent-Health-Monitor",
                "Content-Type": "application/json",
            },
        )
        status = 0
        for delay in _WRITE_RETRY_DELAYS:
            if delay:
                time.sleep(delay)
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    raw = response.read()
                    return {} if not raw else json.loads(raw.decode("utf-8"))
            except HTTPError as exc:
                status = exc.code
                if status in _RETRYABLE_STATUS or status >= 500:
                    continue
                raise AlertSinkError(status) from None
            except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise RuntimeError(f"Alert issue API failed ({type(exc).__name__})") from None
        raise AlertSinkError(status)

    def _all_alert_issues(self) -> list[dict]:
        owner, name = DEFAULT_REPOSITORY.split("/", 1)
        output = []
        for page in range(1, 11):
            payload = self._request(
                "GET",
                f"/repos/{quote(owner)}/{quote(name)}/issues?state=all&per_page=100&page={page}",
            )
            if not isinstance(payload, list):
                raise RuntimeError("GitHub returned malformed issue list")
            output.extend(
                item for item in payload
                if isinstance(item, dict)
                and "pull_request" not in item
                and isinstance(item.get("title"), str)
                and item["title"].startswith(_ALERT_PREFIX)
            )
            if len(payload) < 100:
                return output
        raise RuntimeError("Alert issue history exceeds the bounded pagination limit")

    def _upsert(self, alert: AgentAlert, existing: dict | None) -> None:
        owner, name = DEFAULT_REPOSITORY.split("/", 1)
        prefix = f"/repos/{quote(owner)}/{quote(name)}"
        if existing is not None and existing.get("state") == "closed":
            # A human-closed alert is acknowledged; never reopen it automatically.
            return
        if existing is None:
            self._request("POST", f"{prefix}/issues", {
                "title": alert.title, "body": alert.body,
            })
            time.sleep(self.write_interval)
        else:
            number = existing.get("number")
            if isinstance(number, int):
                self._request("PATCH", f"{prefix}/issues/{number}", {
                    "body": alert.body, "state": "open",
                })
                time.sleep(self.write_interval)

    def sync_task_alerts(self, alerts: tuple[AgentAlert, ...]) -> dict[str, int]:
        issues = self._all_alert_issues()
        by_title = {item["title"]: item for item in issues}
        active_titles = {alert.title for alert in alerts}
        created = updated = closed = 0
        for alert in alerts:
            existing = by_title.get(alert.title)
            self._upsert(alert, existing)
            if existing is None:
                created += 1
            elif existing.get("state") == "open" and existing.get("body") != alert.body:
                updated += 1
        owner, name = DEFAULT_REPOSITORY.split("/", 1)
        prefix = f"/repos/{quote(owner)}/{quote(name)}"
        for title, issue in by_title.items():
            if not title.startswith(f"{_ALERT_PREFIX} Task ") or title in active_titles:
                continue
            if issue.get("state") != "open":
                continue
            number = issue.get("number")
            if isinstance(number, int):
                self._request("PATCH", f"{prefix}/issues/{number}", {
                    "state": "closed",
                    "body": (issue.get("body") or "") + "\n\nResolved: task is no longer blocked, failed, or lease-expired.",
                })
                closed += 1
        return {"created": created, "updated": updated, "closed": closed}

    def _latest_successful_coordinator_run_id(self) -> int | None:
        owner, name = DEFAULT_REPOSITORY.split("/", 1)
        payload = self._request(
            "GET",
            f"/repos/{quote(owner)}/{quote(name)}/actions/workflows/"
            f"{_COORDINATOR_WORKFLOW}/runs?status=success&per_page=1",
        )
        if not isinstance(payload, dict):
            return None
        runs = payload.get("workflow_runs")
        if not isinstance(runs, list) or not runs:
            return None
        run_id = runs[0].get("id") if isinstance(runs[0], dict) else None
        if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id < 1:
            return None
        return run_id

    def close_superseded_workflow_alerts(self) -> int:
        """Close per-run coordinator alerts once a later run has succeeded.

        A scheduled failure alert is resolved by the next green run. Without
        this, every failed run leaves an issue open forever and the alert
        channel stops meaning anything.
        """
        latest = self._latest_successful_coordinator_run_id()
        if latest is None:
            return 0
        owner, name = DEFAULT_REPOSITORY.split("/", 1)
        prefix = f"/repos/{quote(owner)}/{quote(name)}"
        closed = 0
        for issue in self._all_alert_issues():
            title = issue.get("title")
            if not isinstance(title, str) or not title.startswith(_COORDINATOR_RUN_TITLE):
                continue
            if issue.get("state") != "open":
                continue
            suffix = title[len(_COORDINATOR_RUN_TITLE):].strip()
            if not suffix.isdigit() or int(suffix) >= latest:
                continue
            number = issue.get("number")
            if isinstance(number, int):
                self._request("PATCH", f"{prefix}/issues/{number}", {
                    "state": "closed",
                    "body": (issue.get("body") or "") + "\n\n" + _COORDINATOR_RUN_ALERT_BODY,
                })
                closed += 1
                time.sleep(self.write_interval)
        return closed

    def create_workflow_alert(self, alert: AgentAlert) -> bool:
        issues = self._all_alert_issues()
        existing = next((item for item in issues if item.get("title") == alert.title), None)
        if existing is not None:
            self._upsert(alert, existing)
            return False
        self._upsert(alert, None)
        return True


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN", "")
    sink = GitHubIssueAlertSink(token)
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    if event_name == "workflow_run":
        event_path = os.environ.get("GITHUB_EVENT_PATH", "")
        try:
            event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            print(json.dumps({"ok": False, "error": "workflow_event_unavailable"}))
            return 2
        alert = build_workflow_alert(event)
        if alert is None:
            print(json.dumps({"ok": True, "workflow_alert": "not_required"}))
            return 0
        created = sink.create_workflow_alert(alert)
        print(json.dumps({"ok": True, "workflow_alert_created": created}))
        return 0

    try:
        store = GitHubContentsLedgerStore(token=token)
        version = store.load()
        alerts = build_task_alerts(version.snapshot, datetime.now(timezone.utc))
        result = sink.sync_task_alerts(alerts)
        try:
            result["workflow_alerts_closed"] = sink.close_superseded_workflow_alerts()
        except (AlertSinkError, RuntimeError):
            # Reading workflow runs needs `actions: read`. Cleanup is a
            # convenience; it must never fail the alert sync that carries the
            # real signal.
            result["workflow_alerts_closed"] = None
    except AlertSinkError as exc:
        # The status code is safe to publish; the response body is not.
        print(json.dumps({
            "ok": False, "error": f"agent_monitor_failed_HTTP_{exc.status}",
        }, sort_keys=True))
        return 1
    except Exception as exc:  # noqa: BLE001 - never emit token-bearing exception text
        print(json.dumps({
            "ok": False, "error": f"agent_monitor_failed_{type(exc).__name__}",
        }, sort_keys=True))
        return 1
    print(json.dumps({
        "ok": True, "active_task_alerts": len(alerts),
        **queued_age_report(version.snapshot, datetime.now(timezone.utc)),
        **result,
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
