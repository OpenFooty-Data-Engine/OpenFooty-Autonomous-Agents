from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from openfooty_agents.providers.cooldowns import FileCooldownStore
from openfooty_agents.providers.provider_quota import (
    ProviderQuotaLedger,
    quota_ledger_from_environment,
)

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)


class ProviderQuotaTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)

    def _ledger(self, limits=None):
        return ProviderQuotaLedger(
            FileCooldownStore(Path(self._temp.name) / "provider-quota.json"),
            limits=limits or {"gemini": 2, "cloudflare": 1},
            now=lambda: NOW,
        )

    def test_daily_limit_is_per_provider(self):
        ledger = self._ledger()

        ledger.record_success("gemini", now=NOW)
        ledger.record_success("gemini", now=NOW)

        self.assertIs(ledger.status("gemini", now=NOW)["quota_exhausted"], True)
        self.assertIs(ledger.status("gemini", now=NOW)["available"], False)
        self.assertIs(ledger.status("cloudflare", now=NOW)["available"], True)

    def test_failure_records_a_provider_cooldown(self):
        ledger = self._ledger()

        ledger.record_failure(
            "cloudflare", outcome="transient", retry_after_seconds=120, now=NOW,
        )

        status = ledger.status("cloudflare", now=NOW)
        self.assertIs(status["available"], False)
        self.assertEqual(status["cooldown_until_utc"], "2026-12-16T10:02:00Z")
        self.assertEqual(status["retry_after_seconds"], 120)

    def test_route_skips_an_exhausted_provider_and_uses_the_next(self):
        from openfooty_agents.providers.completion_route import build_evidence_investigator
        from openfooty_agents.providers.http_adapters import ModelResponse, ProviderConfig

        ledger = self._ledger({"gemini": 1, "cloudflare": 5})
        ledger.record_success("gemini", now=NOW)
        fallback = ModelResponse(
            "cloudflare", "@cf/model",
            '{"proposed_value": "Emirates Stadium", "evidence_id": "ev_1", "confidence": 0.8}',
        )

        with patch(
            "openfooty_agents.providers.completion_route.generate_gemini_with_model_fallback",
        ) as gemini_call, patch(
            "openfooty_agents.providers.completion_route.load_provider_config",
            return_value=ProviderConfig(
                "cloudflare", "secret", "@cf/model", account_id="account",
                zero_cost_confirmed=True,
            ),
        ), patch(
            "openfooty_agents.providers.completion_route.generate",
            return_value=fallback,
        ):
            investigate = build_evidence_investigator(
                ledger=object(),
                providers=("gemini", "cloudflare"),
                provider_quota=ledger,
            )
            self.assertIs(investigate("prompt"), fallback)

        gemini_call.assert_not_called()

    def test_quota_is_opt_in_from_environment(self):
        self.assertIsNone(quota_ledger_from_environment({}))
        self.assertIsNone(
            quota_ledger_from_environment({"OPENFOOTY_PROVIDER_QUOTA_ENABLED": "false"})
        )

    def test_invalid_daily_limit_falls_back_to_defaults(self):
        ledger = quota_ledger_from_environment({
            "OPENFOOTY_PROVIDER_QUOTA_ENABLED": "true",
            "OPENFOOTY_PROVIDER_DAILY_LIMITS": '{"gemini": -1}',
        })

        self.assertEqual(ledger.limits["gemini"], 50)
        self.assertIn("non-negative", ledger.configuration_error)

    def test_unknown_store_mode_falls_back_to_file(self):
        ledger = quota_ledger_from_environment({
            "OPENFOOTY_PROVIDER_QUOTA_ENABLED": "true",
            "OPENFOOTY_PROVIDER_QUOTA_STORE": "githbu",
            "OPENFOOTY_PROVIDER_QUOTA_PATH": str(
                Path(self._temp.name) / "fallback-provider-quota.json"
            ),
        })

        self.assertIn("store", ledger.configuration_error)
        self.assertTrue(Path(ledger.store.path).name.endswith("fallback-provider-quota.json"))

    def test_github_store_without_a_token_falls_back_to_file(self):
        ledger = quota_ledger_from_environment({
            "OPENFOOTY_PROVIDER_QUOTA_ENABLED": "true",
            "OPENFOOTY_PROVIDER_QUOTA_STORE": "github",
            "OPENFOOTY_PROVIDER_QUOTA_PATH": str(
                Path(self._temp.name) / "fallback-provider-quota.json"
            ),
        })

        self.assertIn("GITHUB_TOKEN", ledger.configuration_error)
        self.assertTrue(Path(ledger.store.path).name.endswith("fallback-provider-quota.json"))

    def test_model_ledger_stays_local_without_explicit_github_opt_in(self):
        from unittest.mock import patch
        from openfooty_agents.providers.completion_route import _default_quota_ledger
        from openfooty_agents.providers.gemini_model_router import QuotaLedger

        with patch.dict(os.environ, {
            "GITHUB_TOKEN": "unrelated-token",
            "GEMINI_QUOTA_LEDGER_STORE": "file",
        }, clear=False):
            ledger = _default_quota_ledger()

        self.assertIsInstance(ledger, QuotaLedger)

    def test_github_store_with_a_token_is_the_enabled_production_path(self):
        from openfooty_agents.providers.provider_quota import _LedgerQuotaStore

        ledger = quota_ledger_from_environment({
            "OPENFOOTY_PROVIDER_QUOTA_ENABLED": "true",
            "OPENFOOTY_PROVIDER_QUOTA_STORE": "github",
            "GITHUB_TOKEN": "test-token",
        })

        self.assertIsNone(ledger.configuration_error)
        self.assertIsInstance(ledger.store, _LedgerQuotaStore)

    def test_ledger_save_preserves_unrelated_document_keys(self):
        from openfooty_agents.providers.provider_quota import _LedgerQuotaStore

        class FakeStore:
            def __init__(self):
                self.saved = None

            def load_json_document(self):
                return {
                    "version": 1,
                    "providers": {"gemini": {"requests_today": 1}},
                    "owner_note": "keep",
                }, "sha"

            def save_json_document(self, document, expected_blob_sha):
                self.saved = (document, expected_blob_sha)
                return "new-sha"

        store = FakeStore()
        _LedgerQuotaStore(store).save({"cloudflare": {"requests_today": 2}})

        document, blob_sha = store.saved
        self.assertEqual(blob_sha, "sha")
        self.assertEqual(document["owner_note"], "keep")
        self.assertEqual(document["providers"]["gemini"]["requests_today"], 1)
        self.assertEqual(document["providers"]["cloudflare"]["requests_today"], 2)

    def test_ledger_save_reloads_after_a_cas_conflict(self):
        from openfooty_agents.coordinator.ledger import LedgerConflictError
        from openfooty_agents.providers.provider_quota import _LedgerQuotaStore

        class ConflictStore:
            def __init__(self):
                self.attempts = 0

            def load_json_document(self):
                self.attempts += 1
                return {
                    "version": 1,
                    "providers": {"gemini": {"requests_today": self.attempts}},
                }, f"sha-{self.attempts}"

            def save_json_document(self, document, expected_blob_sha):
                if expected_blob_sha == "sha-1":
                    raise LedgerConflictError("conflict")
                return "sha-2"

        store = ConflictStore()
        _LedgerQuotaStore(store).save({"cloudflare": {"requests_today": 3}})

        self.assertEqual(store.attempts, 2)


if __name__ == "__main__":
    unittest.main()
