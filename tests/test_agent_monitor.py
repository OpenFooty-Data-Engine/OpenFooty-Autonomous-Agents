from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import unittest

from openfooty_agents.coordinator.intake import parse_task_definition
from openfooty_agents.coordinator.ledger import LedgerSnapshot, TaskClaim
from openfooty_agents.coordinator.monitor import build_task_alerts, build_workflow_alert
from openfooty_agents.coordinator.scheduler import TaskStatus


NOW = datetime(2026, 12, 6, 18, 0, tzinfo=timezone.utc)
REPOSITORY = "OpenFooty-Data-Engine/football-prediction-app"


def task():
    return parse_task_definition(json.dumps({
        "task_id": "issue-901",
        "repository": REPOSITORY,
        "title": "Repair the failing parser",
        "priority": 1,
        "work_items": [{
            "item_id": "parser",
            "title": "Fix parser",
            "paths": ["src/parser.py"],
            "acceptance_criteria": ["Parser tests pass"],
        }],
        "acceptance_criteria": ["No regression"],
    }))


class AgentMonitorTests(unittest.TestCase):
    def test_alerts_blocked_and_failed_tasks(self):
        blocked = replace(
            task(), status=TaskStatus.BLOCKED, attempts=2,
            last_error="Executor failed (configuration)",
        )
        failed = replace(
            task(), task_id="issue-902", status=TaskStatus.FAILED,
            attempts=3, last_error="Executor failed (invalid_output)",
            failure_class="invalid_output",
        )
        alerts = build_task_alerts(LedgerSnapshot((blocked, failed)), NOW)
        self.assertEqual(len(alerts), 2)
        self.assertIn("issue-901", alerts[0].title)
        self.assertIn("blocked", alerts[0].body)
        # A legacy record has no class; the body says so rather than inventing one.
        self.assertIn("Failure class:** not recorded", alerts[0].body)
        self.assertIn("issue-902", alerts[1].title)
        self.assertIn("3/3", alerts[1].body)
        self.assertIn("`invalid_output`", alerts[1].body)

    def test_alerts_expired_worker_lease_before_recovery(self):
        running = replace(
            task(), status=TaskStatus.RUNNING, owner="worker",
            reconnaissance_sha="a" * 64,
            reconnaissance_base_sha="b" * 40,
        )
        claim = TaskClaim(
            task_id=running.task_id,
            owner="worker",
            claimed_at=(NOW - timedelta(minutes=40)).isoformat(),
            expires_at=(NOW - timedelta(minutes=10)).isoformat(),
        )
        alerts = build_task_alerts(LedgerSnapshot((running,), (claim,)), NOW)
        self.assertEqual(len(alerts), 1)
        self.assertIn("expired_lease", alerts[0].body)

    def test_no_alert_for_healthy_queued_or_completed_task(self):
        queued = task()
        completed = replace(task(), task_id="issue-903", status=TaskStatus.COMPLETED)
        self.assertEqual(build_task_alerts(LedgerSnapshot((queued, completed)), NOW), ())

    def test_workflow_alert_only_for_failed_coordinator_run(self):
        success = {"workflow_run": {
            "name": "Gated production coordinator cycle",
            "conclusion": "success", "id": 12,
        }}
        failure = {"workflow_run": {
            "name": "Gated production coordinator cycle",
            "conclusion": "failure", "id": 13,
            "event": "schedule", "head_sha": "a" * 40,
            "html_url": "https://github.com/example/run/13",
        }}
        self.assertIsNone(build_workflow_alert(success))
        alert = build_workflow_alert(failure)
        self.assertIsNotNone(alert)
        self.assertIn("13", alert.title)
        self.assertIn("https://github.com/example/run/13", alert.body)


if __name__ == "__main__":
    unittest.main()


class AlertSinkRetryTests(unittest.TestCase):
    def _sink(self):
        from openfooty_agents.coordinator.monitor import GitHubIssueAlertSink
        return GitHubIssueAlertSink("token", write_interval_seconds=0)

    def _http_error(self, code):
        from io import BytesIO
        from urllib.error import HTTPError
        return HTTPError("https://api.github.com", code, "error", {}, BytesIO(b""))

    def test_throttled_write_is_retried(self):
        from unittest.mock import patch

        responses = [self._http_error(403), self._http_error(429), None]
        calls = []

        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def read(self):
                return b'{"number": 7}'

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            outcome = responses[len(calls) - 1]
            if outcome is not None:
                raise outcome
            return Response()

        with patch("openfooty_agents.coordinator.monitor.urlopen", fake_urlopen), \
                patch("openfooty_agents.coordinator.monitor.time.sleep"):
            payload = self._sink()._request("GET", "/repos/o/r/issues")
        self.assertEqual(payload, {"number": 7})
        self.assertEqual(len(calls), 3)

    def test_client_error_is_not_retried(self):
        from unittest.mock import patch

        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            raise self._http_error(422)

        with patch("openfooty_agents.coordinator.monitor.urlopen", fake_urlopen), \
                patch("openfooty_agents.coordinator.monitor.time.sleep"):
            with self.assertRaises(Exception) as caught:
                self._sink()._request("POST", "/repos/o/r/issues", {"title": "x"})
        self.assertIn("422", str(caught.exception))
        self.assertEqual(len(calls), 1)

    def test_throttling_after_every_retry_surfaces_the_status(self):
        from unittest.mock import patch

        def fake_urlopen(request, timeout=None):
            raise self._http_error(403)

        with patch("openfooty_agents.coordinator.monitor.urlopen", fake_urlopen), \
                patch("openfooty_agents.coordinator.monitor.time.sleep"):
            with self.assertRaises(Exception) as caught:
                self._sink()._request("GET", "/repos/o/r/issues")
        self.assertIn("403", str(caught.exception))


class SupersededWorkflowAlertTests(unittest.TestCase):
    """A failed-run alert is resolved by the next green coordinator run."""

    def _sink(self, issues, latest_success):
        from openfooty_agents.coordinator.monitor import GitHubIssueAlertSink

        class Sink(GitHubIssueAlertSink):
            def __init__(self):
                super().__init__("token", write_interval_seconds=0)
                self.requests = []

            def _request(self, method, path, payload=None):
                self.requests.append((method, path, payload))
                if "/actions/workflows/" in path:
                    if latest_success is None:
                        return {"workflow_runs": []}
                    return {"workflow_runs": [{"id": latest_success}]}
                if method == "GET" and "/issues" in path:
                    return issues
                return {}

        return Sink()

    def test_alerts_from_runs_older_than_the_last_success_are_closed(self):
        issues = [
            {"number": 11, "state": "open", "title": "[Agent Alert] Coordinator run 500", "body": "old"},
            {"number": 12, "state": "open", "title": "[Agent Alert] Coordinator run 900", "body": "new"},
            {"number": 13, "state": "open", "title": "[Agent Alert] Task issue-1", "body": "task"},
        ]
        sink = self._sink(issues, latest_success=700)
        self.assertEqual(sink.close_superseded_workflow_alerts(), 1)
        patches = [item for item in sink.requests if item[0] == "PATCH"]
        self.assertEqual([item[1].rsplit("/", 1)[-1] for item in patches], ["11"])
        self.assertEqual(patches[0][2]["state"], "closed")

    def test_no_close_when_no_run_has_succeeded(self):
        issues = [
            {"number": 11, "state": "open", "title": "[Agent Alert] Coordinator run 500", "body": "old"},
        ]
        sink = self._sink(issues, latest_success=None)
        self.assertEqual(sink.close_superseded_workflow_alerts(), 0)
        self.assertEqual([item for item in sink.requests if item[0] == "PATCH"], [])

    def test_an_already_closed_issue_is_left_alone(self):
        issues = [
            {"number": 11, "state": "closed", "title": "[Agent Alert] Coordinator run 500", "body": "old"},
        ]
        sink = self._sink(issues, latest_success=700)
        self.assertEqual(sink.close_superseded_workflow_alerts(), 0)


MONITOR_COMMAND = "python -m openfooty_agents.coordinator.monitor"


def _permission_scope(lines: list[str], start: int) -> set[str]:
    """Read a ``permissions:`` block whose key line is ``start``."""
    granted = set()
    for line in lines[start + 1:]:
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= len(lines[start]) - len(lines[start].lstrip()):
            break
        granted.add(line.strip())
    return granted


def _effective_monitor_permissions(text: str) -> set[str]:
    """Return the permission set the monitor job actually runs with.

    A job-level ``permissions`` block replaces the workflow-level one, so
    finding the string somewhere in the file proves nothing.
    """
    lines = text.splitlines()
    jobs_at = next(i for i, line in enumerate(lines) if line.rstrip() == "jobs:")
    top = set()
    for index, line in enumerate(lines[:jobs_at]):
        if line.rstrip() == "permissions:":
            top = _permission_scope(lines, index)
    starts = [
        index for index, line in enumerate(lines[jobs_at:], start=jobs_at)
        if len(line) - len(line.lstrip()) == 2 and line.strip().endswith(":")
    ]
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        block = lines[start:end]
        if not any(MONITOR_COMMAND in line for line in block):
            continue
        for offset, line in enumerate(block):
            if line.strip() == "permissions:":
                return _permission_scope(lines, start + offset)
        return top
    raise AssertionError("no job in this workflow runs the monitor")


class CoordinatorMonitorWorkflowTests(unittest.TestCase):
    def test_every_monitor_caller_can_read_run_conclusions(self):
        from pathlib import Path
        for name in ("agent-health-monitor.yml", "coordinator-cycle.yml"):
            text = (Path(".github/workflows") / name).read_text()
            self.assertIn(
                "actions: read", _effective_monitor_permissions(text),
                f"{name} runs the monitor but cannot read the run it must resolve",
            )

    def test_health_alerts_run_in_one_worker_only(self):
        from pathlib import Path
        workflow = Path(".github/workflows/coordinator-cycle.yml").read_text()
        step = workflow.split("Publish task health alerts", 1)[1].split("run: python -m", 1)[0]
        self.assertIn("matrix.worker_id == 1", step)
