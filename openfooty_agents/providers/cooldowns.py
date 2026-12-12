"""Provider-keyed cooldown ledger shared across coordinator cycles.

A cooling provider is skipped until its expiry instead of being retried on
every cycle. The default store is a small JSON file; the coordinator workflow
restores it from the Actions cache so cooldowns survive across runs.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Mapping

DEFAULT_COOLDOWN_PATH = "state/provider-cooldowns.json"
DAILY_QUOTA_COOLDOWN_SECONDS = 6 * 3600
TRANSIENT_COOLDOWN_SECONDS = 60
MAX_COOLDOWN_SECONDS = 24 * 3600


class FileCooldownStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=self.path.name, dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)


LEDGER_COOLDOWN_PATH = "state/provider-cooldowns.json"


def _validated_cooldowns(document) -> dict[str, str]:
    """Return the expiry map of a versioned cooldown document, or raise."""
    if not isinstance(document, dict):
        raise ValueError("cooldown document is not an object")
    if document and document.get("version") != 1:
        raise ValueError("unsupported cooldown document schema")
    cooldowns = document.get("cooldowns", {}) if document else {}
    if not isinstance(cooldowns, dict):
        raise ValueError("unsupported cooldown document schema")
    validated = {}
    for provider, expiry in cooldowns.items():
        if (
            not isinstance(provider, str) or not provider.strip()
            or not isinstance(expiry, str)
        ):
            raise ValueError("unsupported cooldown document schema")
        validated[provider.strip()] = expiry
    return validated


class LedgerCooldownStore:
    """Provider cooldowns kept in the coordinator's durable private ledger.

    The JSON file is carried by a per-worker Actions cache that is evicted and
    never shared, so a cooling provider could be retried by the other worker or
    after a cache miss. This document lives on the private ledger branch and is
    written with blob-SHA compare-and-swap, so every worker sees one truth.
    """

    def __init__(self, store):
        self.store = store

    def load(self) -> dict:
        document, _ = self.store.load_json_document()
        return _validated_cooldowns(document)

    def save(self, data: dict) -> None:
        for _ in range(3):
            document, blob_sha = self.store.load_json_document()
            existing = _validated_cooldowns(document)
            merged = dict(existing)
            for provider, expiry in data.items():
                if isinstance(expiry, str) and expiry > merged.get(provider, ""):
                    merged[provider] = expiry
            if merged == existing:
                return
            try:
                self.store.save_json_document(
                    {"version": 1, "cooldowns": merged, "updated_at": int(time.time())},
                    blob_sha,
                )
                return
            except Exception as exc:  # noqa: BLE001 - bounded CAS conflict recovery
                if type(exc).__name__ != "LedgerConflictError" and "HTTP 422" not in str(exc):
                    raise
        raise RuntimeError("cooldown ledger remained contended")


class CompositeCooldownStore:
    """Read every store and write every store; the latest deadline wins."""

    def __init__(self, *stores):
        self.stores = tuple(store for store in stores if store is not None)

    def load(self) -> dict:
        merged: dict[str, str] = {}
        for store in self.stores:
            try:
                data = store.load()
            except Exception:  # noqa: BLE001 - a broken store must not block generation
                continue
            for provider, expiry in data.items():
                if isinstance(expiry, str) and expiry > merged.get(provider, ""):
                    merged[provider] = expiry
        return merged

    def save(self, data: dict) -> None:
        for store in self.stores:
            try:
                store.save(data)
            except Exception:  # noqa: BLE001 - one store failing must not drop the other
                continue


def default_cooldown_store(
    environ: Mapping[str, str] | None = None,
):
    values = os.environ if environ is None else environ
    file_store = FileCooldownStore(
        values.get("OPENFOOTY_PROVIDER_COOLDOWN_PATH", "").strip()
        or DEFAULT_COOLDOWN_PATH
    )
    if values.get("OPENFOOTY_PROVIDER_COOLDOWN_STORE", "").strip().casefold() not in {"github", "ledger"}:
        return file_store
    token = values.get("GITHUB_TOKEN", "").strip()
    if not token:
        return file_store
    from openfooty_agents.integrations.github_ledger import GitHubContentsLedgerStore

    ledger_store = LedgerCooldownStore(
        GitHubContentsLedgerStore(token=token, path=LEDGER_COOLDOWN_PATH),
    )
    return CompositeCooldownStore(file_store, ledger_store)


class CooldownLedger:
    """Read and write provider expiries; storage failures never block generation."""

    def __init__(self, store=None, *, now=None):
        self.store = store if store is not None else default_cooldown_store()
        self._data: dict | None = None
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()

    def _load(self) -> dict:
        if self._data is None:
            try:
                loaded = self.store.load()
            except Exception:  # noqa: BLE001 - cooldowns are best effort
                loaded = {}
            self._data = loaded if isinstance(loaded, dict) else {}
        return self._data

    def _persist(self, data: dict) -> None:
        self._data = data
        try:
            self.store.save(data)
        except Exception:  # noqa: BLE001 - cooldowns are best effort
            pass

    def unavailable_until(
        self, provider: str, now: datetime | None = None,
    ) -> datetime | None:
        with self._lock:
            raw = self._load().get(provider)
        if not isinstance(raw, str):
            return None
        try:
            until = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if until.tzinfo is None:
            return None
        return None if (now or self._now()) >= until else until

    def defer(
        self, provider: str, seconds: float, now: datetime | None = None,
    ) -> datetime:
        current = now or self._now()
        if current.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        bounded = min(MAX_COOLDOWN_SECONDS, max(1.0, float(seconds)))
        expiry = current + timedelta(seconds=bounded)
        with self._lock:
            data = dict(self._load())
            data[provider] = expiry.astimezone(timezone.utc).isoformat()
            self._persist(data)
        return expiry

    def clear(self, provider: str) -> None:
        with self._lock:
            data = dict(self._load())
            if data.pop(provider, None) is not None:
                self._persist(data)

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return {
                provider: expiry
                for provider, expiry in self._load().items()
                if isinstance(expiry, str)
            }
