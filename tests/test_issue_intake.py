from __future__ import annotations

import unittest

from openfooty_agents.coordinator.issue_intake import (
    _trusted_authors_from_policy,
    parse_issue_task, main,
)


BODY = """### Target repository
OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox

### Agent seat
engineering

### Priority
1

### Work items (JSON array)
[
  {
    "item_id": "sandbox-test",
    "title": "Update sandbox test",
    "paths": ["tests/test_agent_sandbox.py"],
    "acceptance_criteria": ["Focused tests pass"]
  }
]

### Task acceptance criteria
Only the approved sandbox file changes

### Dependencies (optional)

### Maximum attempts
3
"""


def make_event(*, association: str, login: str) -> dict:
    return {
        "action": "opened",
        "repository": {
            "full_name": "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents",
        },
        "issue": {
            "number": 72,
            "title": "[Agent Task] Verify trusted owner intake",
            "body": BODY,
            "author_association": association,
            "user": {"login": login},
        },
    }


class IssueIntakeIdentityTests(unittest.TestCase):
    def test_trusted_author_allowlist_is_read_from_policy(self):
        self.assertEqual(
            _trusted_authors_from_policy('{"trusted_submitter_logins":["owner-login","",7],"auditor_logins":["reviewer"]}'),
            {"owner-login"},
        )
        self.assertNotIn(
            "reviewer",
            _trusted_authors_from_policy('{"trusted_submitter_logins":["owner-login"],"auditor_logins":["reviewer"]}'),
        )
        self.assertEqual(_trusted_authors_from_policy("not-json"), set())

    def test_configured_trusted_owner_can_submit_via_github_app(self):
        task = parse_issue_task(
            make_event(association="BOT", login="jacksonader003-ship-it"),
            trusted_authors={"jacksonader003-ship-it"},
        )
        self.assertEqual(
            task.repository,
            "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox",
        )
        self.assertEqual(task.task_id, "issue-72")

    def test_untrusted_app_mediated_submitter_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "configured trusted owner allowlist"):
            parse_issue_task(
                make_event(association="BOT", login="untrusted-bot"),
                trusted_authors={"jacksonader003-ship-it"},
            )

    def test_existing_member_association_remains_accepted(self):
        task = parse_issue_task(
            make_event(association="MEMBER", login="member-account"),
        )
        self.assertEqual(task.role, "engineering")


    def test_intake_requires_owner_controlled_policy_and_does_not_fall_back_to_repo_file(self):
        import contextlib
        import io
        import json
        import os
        from unittest.mock import patch

        output = io.StringIO()
        with (
            patch.dict(os.environ, {
                "GITHUB_EVENT_PATH": "/unused/event.json",
                "GITHUB_TOKEN": "test-token",
            }, clear=True),
            patch("openfooty_agents.coordinator.issue_intake.Path.read_text",
                  return_value=json.dumps(make_event(association="OWNER", login="owner"))),
            patch("openfooty_agents.coordinator.issue_intake._refresh_authoritative_issue_authorization",
                  side_effect=lambda event, token: event),
            contextlib.redirect_stdout(output),
        ):
            code = main()

        self.assertEqual(code, 2)
        self.assertIn("Owner-controlled OPENFOOTY_RUNTIME_POLICY_JSON is required", output.getvalue())


if __name__ == "__main__":
    unittest.main()
