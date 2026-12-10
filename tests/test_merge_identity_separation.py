import inspect
from types import SimpleNamespace
import unittest

from openfooty_agents.coordinator.github_merge_runtime import execute_gate


class MergeIdentitySeparationTests(unittest.TestCase):
    def test_execution_requires_distinct_publisher_evidence_and_merge_clients(self):
        merge_api = object()
        policy = SimpleNamespace(enabled=True, dry_run=False)
        with self.assertRaisesRegex(RuntimeError, "publisher evidence/review and dedicated merge identities"):
            execute_gate(
                merge_api, "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents",
                341, policy, execute=True,
            )

    def test_distinct_client_objects_cannot_reuse_the_same_merge_token(self):
        class Client:
            def __init__(self, token):
                self.token = token

        merge_api = Client("same-secret")
        publisher_api = Client("same-secret")
        policy = SimpleNamespace(enabled=True, dry_run=False)
        with self.assertRaisesRegex(RuntimeError, "publisher evidence/review and dedicated merge identities"):
            execute_gate(
                merge_api, "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents",
                341, policy, execute=True,
                evidence_api=publisher_api, review_api=publisher_api,
            )

    def test_publisher_credentials_are_not_accepted_as_merge_fallback(self):
        parameters = inspect.signature(execute_gate).parameters
        self.assertIn("merge_fallback_api", parameters)
        source = inspect.getsource(execute_gate)
        self.assertIn("intentionally ignored", source)
        self.assertNotIn("merge_fallback_api.request", source)


if __name__ == "__main__":
    unittest.main()
