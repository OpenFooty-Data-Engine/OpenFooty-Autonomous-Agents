"""Provider-level request budget and cooldown ledger.

Model cooldowns answer "which model failed"; this ledger answers "how much of
each provider's daily allowance has this project already used". The two are
separate because one provider can expose several free models with one quota.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Mapping

from openfooty_agents.coordinator.ledger import LedgerConflictError
from openfooty_agents.providers.cooldowns import FileCooldownStore

_LOGGER = logging.getLogger(__name__)
DEFAULT_PATH = "state/provider-quota.json"
DOCUMENT_VERSION = 1
DEFAULT_DAILY_LIMITS = {
    "gemini": 50,
    "cloudflare": 50,
    "kilo": 50,
    "openrouter": 50,
}


def _utc(value: datetime | None = None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("provider quota timestamps must be timezone-aware")
    return current.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return _utc(value).isoformat(timespec="seconds").replace("+00:00", "Z")


def _limits_from_environment(environ: Mapping[str, str]) -> dict[str, int]:
    raw = environ.get("OPENFOOTY_PROVIDER_DAILY_LIMITS", "").strip()
    limits = dict(DEFAULT_DAILY_LIMITS)
    if not raw:
        return limits
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("OPENFOOTY_PROVIDER_DAILY_LIMITS must be a JSON object")
    for provider, value in parsed.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("provider daily limits must be non-negative integers")
        limits[str(provider).strip().lower()] = value
    return limits


class _LedgerQuotaStore:
    def __init__(self, store):
        self.store = store

    def load(self) -> dict:
        document, _ = self.store.load_json_document()
        if not document:
            return {}
        if document.get("version") != DOCUMENT_VERSION:
            raise ValueError("unsupported provider quota document schema")
        providers = document.get("providers", {})
        return providers if isinstance(providers, dict) else {}

    def save(self, data: dict) -> None:
        """Merge and compare-and-swap the shared quota document.

        The GitHub store rejects a write whose expected blob SHA is stale, so a
        concurrent run cannot be overwritten. A rejected write reloads and
        re-merges before retrying.
        """
        for _ in range(3):
            document, blob_sha = self.store.load_json_document()
            document = dict(document) if isinstance(document, dict) else {}
            existing = document.get("providers", {})
            if not isinstance(existing, dict):
                existing = {}
            merged = dict(existing)
            merged.update(data)
            document["version"] = DOCUMENT_VERSION
            document["providers"] = merged
            document["updated_at"] = int(time.time())
            try:
                self.store.save_json_document(document, blob_sha)
                return
            except LedgerConflictError:
                continue
        raise RuntimeError("provider quota ledger remained contended")


def default_quota_store(environ: Mapping[str, str] | None = None):
    values = os.environ if environ is None else environ
    path = values.get("OPENFOOTY_PROVIDER_QUOTA_PATH", "").strip() or DEFAULT_PATH
    mode = values.get("OPENFOOTY_PROVIDER_QUOTA_STORE", "").strip().casefold()
    if mode not in {"", "file", "github", "ledger"}:
        raise ValueError(f"Unsupported provider quota store: {mode}")
    if mode not in {"github", "ledger"}:
        return FileCooldownStore(path)
    token = values.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise ValueError("GITHUB_TOKEN is required for the GitHub provider quota store")
    from openfooty_agents.integrations.github_ledger import GitHubContentsLedgerStore

    return _LedgerQuotaStore(
        GitHubContentsLedgerStore(token=token, path=path),
    )


def quota_ledger_from_environment(
    environ: Mapping[str, str] | None = None,
) -> ProviderQuotaLedger | None:
    """Return a ledger only when the owner explicitly enabled provider quotas.

    Callers must treat None as "tracking disabled", not as an empty ledger.
    """
    values = os.environ if environ is None else environ
    if values.get("OPENFOOTY_PROVIDER_QUOTA_ENABLED", "").strip().lower() != "true":
        return None
    return ProviderQuotaLedger.from_environment(values)


class ProviderQuotaLedger:
    """Track one provider's daily request count and cooldown state."""

    def __init__(
        self,
        store=None,
        *,
        limits: Mapping[str, int] | None = None,
        now=None,
    ):
        self.store = store if store is not None else default_quota_store()
        self.limits = dict(limits if limits is not None else DEFAULT_DAILY_LIMITS)
        self.configuration_error: str | None = None
        self.last_save_error: str | None = None
        self._status_cache: dict[tuple[str, str], dict] = {}
        self._now = now or (lambda: datetime.now(timezone.utc))

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None):
        """Build a best-effort ledger from environment configuration.

        Invalid limits fall back to defaults, and an unusable shared store
        falls back to a local file store. Both failures are reported through
        ``configuration_error`` rather than aborting the worker.
        """
        values = os.environ if environ is None else environ
        errors = []
        try:
            limits = _limits_from_environment(values)
        except (ValueError, json.JSONDecodeError) as exc:
            limits = dict(DEFAULT_DAILY_LIMITS)
            errors.append(str(exc))
        try:
            store = default_quota_store(values)
        except ValueError as exc:
            store = FileCooldownStore(
                values.get("OPENFOOTY_PROVIDER_QUOTA_PATH", "").strip() or DEFAULT_PATH
            )
            errors.append(str(exc))
        ledger = cls(store, limits=limits)
        ledger.configuration_error = "; ".join(errors) or None
        return ledger

    def _load(self) -> dict:
        try:
            data = self.store.load()
        except Exception:  # noqa: BLE001 - quota state is best effort
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        try:
            self.store.save(data)
            self.last_save_error = None
        except Exception as exc:  # noqa: BLE001 - a broken ledger must not block work
            self.last_save_error = f"{type(exc).__name__}: {exc}"
            _LOGGER.warning(
                "provider quota ledger write failed: %s", type(exc).__name__,
            )

    def status(self, provider: str, now: datetime | None = None) -> dict:
        current = _utc(now or self._now())
        name = str(provider or "").strip().lower()
        day = current.date().isoformat()
        cache_key = (day, name)
        if now is None and cache_key in self._status_cache:
            return dict(self._status_cache[cache_key])
        record = self._load().get(name)
        record = dict(record) if isinstance(record, dict) else {}
        cooldown_raw = record.get("cooldown_until_utc")
        cooldown_until = None
        if isinstance(cooldown_raw, str):
            try:
                parsed = datetime.fromisoformat(cooldown_raw)
            except ValueError:
                parsed = None
            if parsed is not None and parsed.tzinfo is not None and parsed > current:
                cooldown_until = parsed
        requests_today = int(record.get("requests_today") or 0) if record.get("day") == day else 0
        limit = int(self.limits.get(name, 0) or 0)
        quota_exhausted = limit > 0 and requests_today >= limit
        available = cooldown_until is None and not quota_exhausted
        retry_after = 0.0
        if cooldown_until is not None:
            retry_after = max(0.0, (cooldown_until - current).total_seconds())
        result = {
            "provider": name,
            "available": available,
            "requests_today": requests_today,
            "successes_today": int(record.get("successes_today") or 0)
            if record.get("day") == day else 0,
            "failures_today": int(record.get("failures_today") or 0)
            if record.get("day") == day else 0,
            "daily_limit": limit,
            "quota_exhausted": quota_exhausted,
            "cooldown_until_utc": _iso(cooldown_until) if cooldown_until else None,
            "retry_after_seconds": retry_after,
            "entitlement_state": str(record.get("entitlement_state") or "OWNER_VERIFIED_FREE"),
        }
        if now is None:
            self._status_cache[cache_key] = result
        return result

    def record_success(self, provider: str, *, now: datetime | None = None) -> dict:
        return self._record(provider, outcome="success", now=now)

    def record_failure(
        self,
        provider: str,
        *,
        outcome: str,
        retry_after_seconds: float | None = None,
        now: datetime | None = None,
    ) -> dict:
        return self._record(
            provider,
            outcome=outcome,
            retry_after_seconds=retry_after_seconds,
            now=now,
        )

    def _record(
        self,
        provider: str,
        *,
        outcome: str,
        retry_after_seconds: float | None = None,
        now: datetime | None = None,
    ) -> dict:
        current = _utc(now or self._now())
        name = str(provider or "").strip().lower()
        data = self._load()
        record = dict(data.get(name) or {}) if isinstance(data.get(name), dict) else {}
        day = current.date().isoformat()
        if record.get("day") != day:
            record["requests_today"] = 0
            record["successes_today"] = 0
            record["failures_today"] = 0
            record["day"] = day
        record["requests_today"] = int(record.get("requests_today") or 0) + 1
        if outcome == "success":
            record["successes_today"] = int(record.get("successes_today") or 0) + 1
        else:
            record["failures_today"] = int(record.get("failures_today") or 0) + 1
        record["last_outcome"] = str(outcome)
        record["last_updated_utc"] = _iso(current)
        record["entitlement_state"] = "OWNER_VERIFIED_FREE"
        if retry_after_seconds is not None:
            seconds = min(24 * 3600, max(1.0, float(retry_after_seconds)))
            record["cooldown_until_utc"] = _iso(current + timedelta(seconds=seconds))
        data[name] = record
        self._save(data)
        self._status_cache.clear()
        return self.status(name, now=current)

    def snapshot(self) -> dict:
        snapshot = {
            provider: self.status(provider)
            for provider in sorted(set(self.limits) | set(self._load()))
        }
        if self.configuration_error:
            snapshot["configuration_error"] = self.configuration_error
        if self.last_save_error:
            snapshot["last_save_error"] = self.last_save_error
        return snapshot
