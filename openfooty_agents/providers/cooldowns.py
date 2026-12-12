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


def default_cooldown_store(
    environ: Mapping[str, str] | None = None,
) -> FileCooldownStore:
    values = os.environ if environ is None else environ
    return FileCooldownStore(
        values.get("OPENFOOTY_PROVIDER_COOLDOWN_PATH", "").strip()
        or DEFAULT_COOLDOWN_PATH
    )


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
