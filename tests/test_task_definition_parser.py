import json
import unittest

from openfooty_agents.coordinator.intake import parse_task_definition
from openfooty_agents.coordinator.scheduler import TaskStatus


def valid_payload():
    return {
        "task_id": "task-demo",
        "repository": "OpenFooty-Data-Engine/football-prediction-app",
        "title": "Update a bounded module",
        "priority": 2,
        "work_items": [{
            "item_id": "change-one",
            "title": "Update one module",
            "paths": ["src/module.py"],
            "acceptance_criteria": ["Focused tests pass"],
        }],
        "acceptance_criteria": ["Patch is scoped and tested"],
        "dependencies": [],
        "max_attempts": 3,
    }


class TaskDefinitionParserTests(unittest.TestCase):
    def test_parses_strict_json_into_fresh_queued_task(self):
        task = parse_task_definition(json.dumps(valid_payload()))
        self.assertEqual(task.task_id, "task-demo")
        self.assertEqual(task.status, TaskStatus.QUEUED)
        self.assertEqual(task.work_items[0].paths, ("src/module.py",))
        self.assertEqual(task.reconnaissance_sha, "")
        self.assertEqual(task.reconnaissance_base_sha, "")

    def test_accepts_task_role_but_rejects_auditor_seat(self):
        payload = {**valid_payload(), "role": "data_validation"}
        task = parse_task_definition(json.dumps(payload))
        self.assertEqual(task.role, "data_validation")
        payload["role"] = "auditor"
        with self.assertRaisesRegex(ValueError, "auditor"):
            parse_task_definition(json.dumps(payload))

    def test_rejects_unknown_execution_and_credential_fields(self):
        for key, value in (
            ("status", "running"),
            ("owner", "attacker"),
            ("reconnaissance_sha", "a" * 64),
            ("token", "do-not-accept"),
            ("provider_api_key", "do-not-accept"),
        ):
            with self.subTest(key=key):
                payload = {**valid_payload(), key: value}
                with self.assertRaisesRegex(ValueError, "unsupported fields"):
                    parse_task_definition(json.dumps(payload))

    def test_rejects_unknown_work_item_fields(self):
        payload = valid_payload()
        payload["work_items"][0]["shell_command"] = "curl attacker"
        with self.assertRaisesRegex(ValueError, "strict work-item schema"):
            parse_task_definition(json.dumps(payload))

    def test_rejects_non_string_identity_and_empty_paths(self):
        payload = valid_payload()
        payload["task_id"] = 123
        with self.assertRaisesRegex(ValueError, "identity"):
            parse_task_definition(json.dumps(payload))
        payload = valid_payload()
        payload["work_items"][0]["paths"] = []
        with self.assertRaisesRegex(ValueError, "paths"):
            parse_task_definition(json.dumps(payload))

    def test_rejects_invalid_json_and_oversized_payload(self):
        with self.assertRaisesRegex(ValueError, "valid JSON"):
            parse_task_definition("{bad")
        with self.assertRaisesRegex(ValueError, "64 KiB"):
            parse_task_definition(" " * 65_537)


if __name__ == "__main__":
    unittest.main()
