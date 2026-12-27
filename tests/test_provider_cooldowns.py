import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from openfooty_agents.providers.cooldowns import (
    CooldownLedger, FileCooldownStore, MAX_COOLDOWN_SECONDS,
)

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)


class CooldownLedgerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "cooldowns.json"

    def ledger(self):
        return CooldownLedger(FileCooldownStore(self.path), now=lambda: NOW)

    def test_defer_expires_and_keeps_providers_independent(self):
        ledger = self.ledger()
        self.assertIsNone(ledger.unavailable_until("openrouter"))
        expiry = ledger.defer("openrouter", 120)
        self.assertEqual(expiry, NOW + timedelta(seconds=120))
        self.assertEqual(ledger.unavailable_until("openrouter"), expiry)
        self.assertIsNone(
            ledger.unavailable_until("openrouter", NOW + timedelta(seconds=121)),
        )
        self.assertIsNone(ledger.unavailable_until("runcrate"))

    def test_cooldowns_persist_and_clear(self):
        self.ledger().defer("runcrate", 600)
        self.assertIn("runcrate", self.ledger().snapshot())
        self.ledger().clear("runcrate")
        self.assertEqual(self.ledger().snapshot(), {})

    def test_cooldown_is_bounded(self):
        expiry = self.ledger().defer("ai_gateway", 10**9)
        self.assertEqual(expiry, NOW + timedelta(seconds=MAX_COOLDOWN_SECONDS))

    def test_concurrent_defers_keep_every_provider(self):
        import threading

        ledger = self.ledger()
        threads = [
            threading.Thread(target=ledger.defer, args=(f"provider-{index}", 60))
            for index in range(10)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(ledger.snapshot()), 10)

    def test_store_failure_never_blocks_generation(self):
        class BrokenStore:
            def load(self):
                raise OSError("unavailable")

            def save(self, data):
                raise OSError("unavailable")

        ledger = CooldownLedger(BrokenStore(), now=lambda: NOW)
        self.assertIsNone(ledger.unavailable_until("gemini"))
        self.assertIsNotNone(ledger.defer("gemini", 60))


if __name__ == "__main__":
    unittest.main()


class _FakeLedgerDocumentStore:
    def __init__(self, document=None, conflicts=0):
        self.document = document if document is not None else {}
        self.blob_sha = "sha-1"
        self.conflicts = conflicts
        self.writes = []

    def load_json_document(self):
        return dict(self.document), self.blob_sha

    def save_json_document(self, document, expected_blob_sha):
        if self.conflicts:
            self.conflicts -= 1
            raise _Conflict("HTTP 422 conflict")
        self.writes.append((document, expected_blob_sha))
        self.document = document
        self.blob_sha = "sha-" + str(len(self.writes) + 1)
        return self.blob_sha


class _Conflict(Exception):
    pass


class LedgerCooldownStoreTests(unittest.TestCase):
    """Cooldowns survive a cache miss and are shared by every worker."""

    def test_load_reads_only_versioned_cooldowns(self):
        from openfooty_agents.providers.cooldowns import LedgerCooldownStore

        store = LedgerCooldownStore(_FakeLedgerDocumentStore({
            "version": 1, "cooldowns": {"cloudflare": "2026-12-12T13:00:00+00:00"},
        }))
        self.assertEqual(store.load(), {"cloudflare": "2026-12-12T13:00:00+00:00"})

    def test_an_unsupported_document_is_refused_rather_than_overwritten(self):
        from openfooty_agents.providers.cooldowns import LedgerCooldownStore

        backing = _FakeLedgerDocumentStore({"version": 99, "cooldowns": {}})
        store = LedgerCooldownStore(backing)
        with self.assertRaises(ValueError):
            store.load()
        with self.assertRaises(ValueError):
            store.save({"gemini": "2026-12-12T13:00:00+00:00"})
        self.assertEqual(backing.writes, [])

    def test_save_merges_and_never_shortens_another_workers_deadline(self):
        from openfooty_agents.providers.cooldowns import LedgerCooldownStore

        backing = _FakeLedgerDocumentStore({
            "version": 1,
            "cooldowns": {"gemini": "2026-12-12T18:00:00+00:00"},
        })
        store = LedgerCooldownStore(backing)
        store.save({
            "gemini": "2026-12-12T13:00:00+00:00",
            "cloudflare": "2026-12-12T14:00:00+00:00",
        })
        saved = backing.document["cooldowns"]
        self.assertEqual(saved["gemini"], "2026-12-12T18:00:00+00:00")
        self.assertEqual(saved["cloudflare"], "2026-12-12T14:00:00+00:00")

    def test_a_no_op_save_does_not_write(self):
        from openfooty_agents.providers.cooldowns import LedgerCooldownStore

        backing = _FakeLedgerDocumentStore({
            "version": 1, "cooldowns": {"gemini": "2026-12-12T18:00:00+00:00"},
        })
        LedgerCooldownStore(backing).save({"gemini": "2026-12-12T13:00:00+00:00"})
        self.assertEqual(backing.writes, [])

    def test_a_conflict_is_retried_against_the_fresh_document(self):
        from openfooty_agents.providers.cooldowns import LedgerCooldownStore

        backing = _FakeLedgerDocumentStore(conflicts=1)
        LedgerCooldownStore(backing).save({"gemini": "2026-12-12T13:00:00+00:00"})
        self.assertEqual(len(backing.writes), 1)
        self.assertEqual(backing.document["cooldowns"], {"gemini": "2026-12-12T13:00:00+00:00"})

    def test_a_persistent_conflict_is_bounded(self):
        from openfooty_agents.providers.cooldowns import LedgerCooldownStore

        backing = _FakeLedgerDocumentStore(conflicts=10)
        with self.assertRaises(RuntimeError):
            LedgerCooldownStore(backing).save({"gemini": "2026-12-12T13:00:00+00:00"})


class CompositeCooldownStoreTests(unittest.TestCase):
    def test_load_takes_the_latest_deadline_across_stores(self):
        from openfooty_agents.providers.cooldowns import CompositeCooldownStore

        class Fixed:
            def __init__(self, data):
                self.data = data

            def load(self):
                return self.data

            def save(self, data):
                raise AssertionError("not used")

        store = CompositeCooldownStore(
            Fixed({"gemini": "2026-12-12T13:00:00+00:00"}),
            Fixed({"gemini": "2026-12-12T18:00:00+00:00", "cloudflare": "2026-12-12T14:00:00+00:00"}),
        )
        self.assertEqual(store.load(), {
            "gemini": "2026-12-12T18:00:00+00:00",
            "cloudflare": "2026-12-12T14:00:00+00:00",
        })

    def test_one_broken_store_never_blocks_the_other(self):
        from openfooty_agents.providers.cooldowns import CompositeCooldownStore

        written = []

        class Broken:
            def load(self):
                raise RuntimeError("ledger unavailable")

            def save(self, data):
                raise RuntimeError("ledger unavailable")

        class Working:
            def load(self):
                return {"gemini": "2026-12-12T13:00:00+00:00"}

            def save(self, data):
                written.append(data)

        store = CompositeCooldownStore(Broken(), Working())
        self.assertEqual(store.load(), {"gemini": "2026-12-12T13:00:00+00:00"})
        store.save({"gemini": "2026-12-12T13:00:00+00:00"})
        self.assertEqual(written, [{"gemini": "2026-12-12T13:00:00+00:00"}])

    def test_the_durable_store_is_opt_in(self):
        from openfooty_agents.providers.cooldowns import (
            CompositeCooldownStore, FileCooldownStore, default_cooldown_store,
        )

        self.assertIsInstance(default_cooldown_store({}), FileCooldownStore)
        self.assertIsInstance(
            default_cooldown_store({"OPENFOOTY_PROVIDER_COOLDOWN_STORE": "github"}),
            FileCooldownStore,
            "without a token there is nothing to write to",
        )
        store = default_cooldown_store({
            "OPENFOOTY_PROVIDER_COOLDOWN_STORE": "github",
            "GITHUB_TOKEN": "token",
        })
        self.assertIsInstance(store, CompositeCooldownStore)
        self.assertEqual(len(store.stores), 2)
