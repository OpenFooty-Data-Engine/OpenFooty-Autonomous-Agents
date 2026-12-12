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
        expiry = self.ledger().defer("ai_sdk", 10**9)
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
