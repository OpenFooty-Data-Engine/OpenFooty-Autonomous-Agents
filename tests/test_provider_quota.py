from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from openfooty_agents.providers.cooldowns import FileCooldownStore
from openfooty_agents.providers.provider_quota import (
    ProviderQuotaLedger,
    quota_ledger_from_environment,
)

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)


def _ledger(tmp_path, limits=None):
    return ProviderQuotaLedger(
        FileCooldownStore(tmp_path / "provider-quota.json"),
        limits=limits or {"gemini": 2, "cloudflare": 1},
        now=lambda: NOW,
    )


def test_daily_limit_is_per_provider(tmp_path):
    ledger = _ledger(tmp_path)

    ledger.record_success("gemini", now=NOW)
    ledger.record_success("gemini", now=NOW)

    assert ledger.status("gemini", now=NOW)["quota_exhausted"] is True
    assert ledger.status("gemini", now=NOW)["available"] is False
    assert ledger.status("cloudflare", now=NOW)["available"] is True


def test_failure_records_a_provider_cooldown(tmp_path):
    ledger = _ledger(tmp_path)

    ledger.record_failure(
        "cloudflare", outcome="transient", retry_after_seconds=120, now=NOW,
    )

    status = ledger.status("cloudflare", now=NOW)
    assert status["available"] is False
    assert status["cooldown_until_utc"] == "2026-12-16T10:02:00Z"
    assert status["retry_after_seconds"] == 120


def test_route_skips_an_exhausted_provider_and_uses_the_next(tmp_path):
    from openfooty_agents.providers.completion_route import build_evidence_investigator
    from openfooty_agents.providers.http_adapters import ModelResponse, ProviderConfig

    ledger = _ledger(tmp_path, {"gemini": 1, "cloudflare": 5})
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
        assert investigate("prompt") is fallback

    gemini_call.assert_not_called()


def test_quota_is_opt_in_from_environment():
    assert quota_ledger_from_environment({}) is None
    assert quota_ledger_from_environment({"OPENFOOTY_PROVIDER_QUOTA_ENABLED": "false"}) is None


def test_invalid_daily_limit_is_rejected():
    with pytest.raises(ValueError):
        quota_ledger_from_environment({
            "OPENFOOTY_PROVIDER_QUOTA_ENABLED": "true",
            "OPENFOOTY_PROVIDER_DAILY_LIMITS": '{"gemini": -1}',
        })
