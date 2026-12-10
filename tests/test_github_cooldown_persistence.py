import unittest
import time

from openfooty_agents.coordinator.github_request_governor import GitHubRequestGovernor
from openfooty_agents.coordinator.production_cycle import _persist_github_cooldown_state


class _StateStore:
    def __init__(self, document=None):
        self.document = document or {}
        self.writes = []

    def load_json_document(self):
        return self.document, "blob-sha"

    def save_json_document(self, document, expected_blob_sha):
        self.writes.append((document, expected_blob_sha))
        self.document = document
        return "new-blob-sha"


class GitHubCooldownPersistenceTests(unittest.TestCase):
    def test_persists_only_active_deadlines_and_preserves_other_identity_deadlines(self):
        now = time.time()
        governor = GitHubRequestGovernor()
        governor.load_cooldowns({"publisher-primary": now + 100, "expired": now - 1})
        governor.record_rate_limit("publisher-secondary", {"Retry-After": "90"})
        store = _StateStore({
            "version": 1,
            "cooldowns": {"auditor": now + 200, "expired-old": now - 100},
        })

        status = _persist_github_cooldown_state(store, governor)

        self.assertEqual(status, "saved")
        self.assertEqual(store.writes[0][1], "blob-sha")
        cooldowns = store.document["cooldowns"]
        self.assertEqual(set(cooldowns), {"auditor", "publisher-primary", "publisher-secondary"})
        self.assertAlmostEqual(cooldowns["auditor"], now + 200, delta=1)
        self.assertAlmostEqual(cooldowns["publisher-primary"], now + 100, delta=1)
        self.assertAlmostEqual(cooldowns["publisher-secondary"], now + 90, delta=1)

    def test_does_not_overwrite_unsupported_state_schema(self):
        governor = GitHubRequestGovernor()
        store = _StateStore({"version": 99, "cooldowns": {}})
        self.assertEqual(_persist_github_cooldown_state(store, governor), "unsupported_state_version")
        self.assertEqual(store.writes, [])

    def test_non_github_store_is_reported_without_attempting_persistence(self):
        governor = GitHubRequestGovernor()
        self.assertEqual(_persist_github_cooldown_state(None, governor), "skipped_non_github_ledger_store")


if __name__ == "__main__":
    unittest.main()
