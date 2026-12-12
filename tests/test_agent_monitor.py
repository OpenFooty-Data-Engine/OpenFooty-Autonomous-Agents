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
        )
        alerts = build_task_alerts(LedgerSnapshot((blocked, failed)), NOW)
        self.assertEqual(len(alerts), 2)
        self.assertIn("issue-901", alerts[0].title)
        self.assertIn("blocked", alerts[0].body)
        self.assertIn("issue-902", alerts[1].title)
        self.assertIn("3/3", alerts[1].body)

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


class CoordinatorMonitorWorkflowTests(unittest.TestCase):
    def test_health_alerts_run_in_one_worker_only(self):
        from pathlib import Path
        workflow = Path(".github/workflows/coordinator-cycle.yml").read_text()
        step = workflow.split("Publish task health alerts", 1)[1].split("run: python -m", 1)[0]
        self.assertIn("matrix.worker_id == 1", step)
