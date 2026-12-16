from __future__ import annotations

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

    def test_unknown_store_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            quota_ledger_from_environment({
                "OPENFOOTY_PROVIDER_QUOTA_ENABLED": "true",
                "OPENFOOTY_PROVIDER_QUOTA_STORE": "githbu",
            })


if __name__ == "__main__":
    unittest.main()
