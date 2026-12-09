import io
import json
import unittest
from unittest.mock import patch

from openfooty_agents.coordinator.issue_intake import (
    _refresh_authoritative_issue_authorization,
    parse_issue_task,
)


WORK_ITEMS = """[
  {
    "item_id": "inspect",
    "title": "Inspect provider route",
    "paths": ["src/providers/router.py"],
    "acceptance_criteria": ["Existing behavior is documented"]
  },
  {
    "item_id": "test",
    "title": "Add regression test",
    "paths": ["tests/test_router.py"],
    "acceptance_criteria": ["Focused tests pass"]
  }
]"""


def event(body=None, title="[Agent Task] Audit provider routing", number=51):
    return {
        "action": "opened",
        "repository": {"full_name": "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"},
        "issue": {
            "number": number,
            "author_association": "OWNER",
            "title": title,
            "body": body if body is not None else (
                "### Target repository\nOpenFooty-Data-Engine/football-prediction-app\n\n"
                "### Agent seat\nengineering\n\n"
                "### Priority\n2\n\n"
                f"### Work items (JSON array)\n{WORK_ITEMS}\n\n"
                "### Task acceptance criteria\n- No unapproved files changed\n- Tests pass\n\n"
                "### Dependencies (optional)\n\n"
                "### Maximum attempts\n3"
            ),
        },
    }


class IssueTaskIntakeTests(unittest.TestCase):
    def test_parses_issue_form_into_fresh_task(self):
        task = parse_issue_task(event())
        self.assertEqual(task.task_id, "issue-51")
        self.assertEqual(task.title, "Audit provider routing")
        self.assertEqual(task.priority, 2)
        self.assertEqual(len(task.work_items), 2)
        self.assertEqual(task.acceptance_criteria, (
            "No unapproved files changed", "Tests pass",
        ))
        self.assertEqual(task.max_attempts, 3)

    def test_accepts_fenced_json_and_maps_repository_dropdown(self):
        body = event().copy()
        body["issue"]["body"] = body["issue"]["body"].replace(
            WORK_ITEMS, "```json\n" + WORK_ITEMS + "\n```",
        )
        body["issue"]["body"] = body["issue"]["body"].replace(
            "OpenFooty-Data-Engine/football-prediction-app",
            "OpenFooty-Data-Engine/OpenFooty-Data-Engine",
        )
        task = parse_issue_task(body)
        self.assertEqual(task.repository, "OpenFooty-Data-Engine/OpenFooty-Data-Engine")

    def test_refreshes_stale_issue_author_association_from_github(self):
        submitted = event()
        submitted["issue"]["author_association"] = "NONE"
        submitted["issue"]["user"] = {"login": "jacksonader003-ship-it"}
        metadata = {
            "number": 51,
            "author_association": "MEMBER",
            "user": {"login": "jacksonader003-ship-it"},
        }
        with patch(
            "openfooty_agents.coordinator.issue_intake.urlopen",
            return_value=io.BytesIO(json.dumps(metadata).encode("utf-8")),
        ):
            refreshed = _refresh_authoritative_issue_authorization(submitted, "test-token")
        self.assertEqual(refreshed["issue"]["author_association"], "MEMBER")
        self.assertEqual(refreshed["issue"]["user"]["login"], "jacksonader003-ship-it")
        self.assertEqual(submitted["issue"]["author_association"], "NONE")

    def test_rejects_author_mismatch_during_authorization_refresh(self):
        submitted = event()
        submitted["issue"]["user"] = {"login": "unexpected-user"}
        metadata = {
            "number": 51,
            "author_association": "MEMBER",
            "user": {"login": "different-user"},
        }
        with patch(
            "openfooty_agents.coordinator.issue_intake.urlopen",
            return_value=io.BytesIO(json.dumps(metadata).encode("utf-8")),
        ):
            with self.assertRaisesRegex(ValueError, "author changed"):
                _refresh_authoritative_issue_authorization(submitted, "test-token")

    def test_rejects_issue_author_without_repository_access(self):
        malformed = event()
        malformed["issue"]["author_association"] = "NONE"
        with self.assertRaises(ValueError):
            parse_issue_task(malformed)

    def test_rejects_issue_event_from_non_central_repository(self):
        malformed = event()
        malformed["repository"]["full_name"] = "fork/agent-repo"
        with self.assertRaises(ValueError):
            parse_issue_task(malformed)

    def test_rejects_non_task_issue_and_invalid_sections(self):
        with self.assertRaises(ValueError):
            parse_issue_task(event(title="Ordinary issue"))
        malformed = event()
        malformed["issue"]["body"] = "### Target repository\nmissing other sections"
        with self.assertRaises(ValueError):
            parse_issue_task(malformed)

    def test_issue_form_assigns_selected_agent_seat(self):
        submitted = event()
        submitted["issue"]["body"] = submitted["issue"]["body"].replace(
            "### Agent seat\nengineering", "### Agent seat\ndata_validation",
        )
        task = parse_issue_task(submitted)
        self.assertEqual(task.role, "data_validation")

    def test_rejects_auditor_as_task_assignee(self):
        malformed = event()
        malformed["issue"]["body"] = malformed["issue"]["body"].replace(
            "### Agent seat\nengineering", "### Agent seat\nauditor",
        )
        with self.assertRaises(ValueError):
            parse_issue_task(malformed)

    def test_rejects_invalid_work_items_and_priority(self):
        malformed = event()
        malformed["issue"]["body"] = malformed["issue"]["body"].replace(WORK_ITEMS, "not json")
        with self.assertRaisesRegex(ValueError, "JSON array"):
            parse_issue_task(malformed)
        malformed = event()
        malformed["issue"]["body"] = malformed["issue"]["body"].replace(
            "### Priority\n2", "### Priority\n99",
        )
        with self.assertRaises(ValueError):
            parse_issue_task(malformed)

    def test_rejects_edited_event_and_invalid_issue_number(self):
        malformed = event()
        malformed["action"] = "edited"
        with self.assertRaises(ValueError):
            parse_issue_task(malformed)
        malformed = event(number=0)
        with self.assertRaises(ValueError):
            parse_issue_task(malformed)


if __name__ == "__main__":
    unittest.main()
