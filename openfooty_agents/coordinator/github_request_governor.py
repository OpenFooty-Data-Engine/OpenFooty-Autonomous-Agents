"""Per-cycle GitHub API request budget, safe read cache, and cooldowns.

The governor is shared by the reconciliation's read, audit, publisher, and
merge clients. Cache lifetime is one coordinator cycle; any mutation clears
all cached reads. Cooldowns are identity-scoped so a verified secondary
publisher can still be used when the primary account is rate-limited.
"""
from __future__ import annotations

from collections import OrderedDict
from email.utils import parsedate_to_datetime
from datetime import timezone
from functools import wraps
import math
import os
import threading
import time
from typing import Any, Mapping


def _synchronized(method):
    """Serialise access to shared governor state across concurrent audit threads."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


class GitHubRequestGovernor:
    """Bound requests and cache only successful GET responses for one cycle."""

    _ROLE_IDENTITIES = {
        "publisher_primary": {"jacksonader003-ship-it", "publisher", "primary"},
        "publisher_secondary": {"cyber-ghorst", "secondary"},
        "auditor": {"auditor"},
        "merge": {"merge"},
        "ledger": {"ledger"},
    }
    # The auditor seat acts under a real GitHub login, not the literal word
    # "auditor". Without this the review lane falls into "other" and is starved by
    # the smallest share of the budget while it does the most work.
    _ROLE_LOGIN_ENV = {"auditor": "OPENFOOTY_EXPECTED_AUDITOR_LOGIN"}

    DEFAULT_MAX_REQUESTS = 180
    BUDGET_ENV = "OPENFOOTY_GITHUB_REQUEST_BUDGET"

    def __init__(
        self,
        *,
        max_requests: int | None = None,
        max_cache_entries: int = 128,
        clock=time.time,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        if max_requests is None:
            max_requests = self._budget_from_env(os.environ if environ is None else environ)
        if isinstance(max_requests, bool) or not isinstance(max_requests, int) or max_requests < 1:
            raise ValueError("max_requests must be a positive integer")
        if isinstance(max_cache_entries, bool) or not isinstance(max_cache_entries, int) or max_cache_entries < 1:
            raise ValueError("max_cache_entries must be a positive integer")
        self.max_requests = max_requests
        self.max_cache_entries = max_cache_entries
        self._role_identities = self._configured_role_identities(
            os.environ if environ is None else environ
        )
        # Re-entrant because snapshot() and record_rate_limit() call other
        # governed methods while already holding the lock.
        self._lock = threading.RLock()
        self._clock = clock
        self._requests = 0
        self._cache: OrderedDict[tuple[str, str], tuple[Any, dict[str, str]]] = OrderedDict()
        self._cooldowns: dict[str, float] = {}
        self._metrics = {
            "requests": 0,
            "cached_reads": 0,
            "cache_invalidations": 0,
            "budget_exhaustions": 0,
            "identity_budget_deferrals": 0,
            "cooldown_deferrals": 0,
            "rate_limit_events": 0,
            "publisher_fallbacks": 0,
        }
        self._identity_requests: dict[str, int] = {}
        self._role_requests: dict[str, int] = {}
        self._role_limits = {
            "publisher_primary": max(1, int(max_requests * 0.50)),
            "publisher_secondary": max(1, int(max_requests * 0.35)),
            "auditor": max(1, int(max_requests * 0.30)),
            "merge": max(1, int(max_requests * 0.25)),
            "ledger": max(1, int(max_requests * 0.20)),
            "other": max(1, int(max_requests * 0.15)),
        }
        self._identity_reserves = {
            "publisher_primary": int(max_requests * 0.20),
            "publisher_secondary": int(max_requests * 0.10),
            "auditor": int(max_requests * 0.20),
            "merge": int(max_requests * 0.15),
            "ledger": int(max_requests * 0.10),
        }
        self._identity_headers: dict[str, dict[str, str | int]] = {}
        self._publisher_failovers: list[dict[str, str]] = []

    @_synchronized
    def lookup(self, identity: str, url: str, *, fresh: bool = False):
        if fresh:
            return False, None
        key = (identity, url)
        if key not in self._cache:
            return False, None
        value = self._cache.pop(key)
        self._cache[key] = value
        self._metrics["cached_reads"] += 1
        return True, value

    @classmethod
    def _budget_from_env(cls, environ: Mapping[str, str]) -> int:
        # One review of a large pull request costs more than a hundred calls, and
        # the identity's hourly allowance is thousands, so the review lane sets a
        # ceiling above the default cycle guard rather than treating the guard as
        # the allowance.
        raw = (environ.get(cls.BUDGET_ENV) or "").strip()
        if not raw:
            return cls.DEFAULT_MAX_REQUESTS
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"{cls.BUDGET_ENV} must be a positive integer") from None
        if value < 1:
            raise ValueError(f"{cls.BUDGET_ENV} must be a positive integer")
        return value

    @classmethod
    def _configured_role_identities(cls, environ: Mapping[str, str]) -> dict[str, set[str]]:
        roles = {role: set(identities) for role, identities in cls._ROLE_IDENTITIES.items()}
        for role, variable in cls._ROLE_LOGIN_ENV.items():
            login = (environ.get(variable) or "").strip().casefold()
            if login:
                roles[role].add(login)
        return roles

    def _budget_role(self, identity: str) -> str:
        normalized = identity.strip().casefold()
        if normalized in {"jacksonader003-ship-it", "publisher"}:
            return "publisher_primary"
        if normalized == "cyber-ghorst":
            return "publisher_secondary"
        for role, identities in self._role_identities.items():
            if normalized in identities:
                return role
        return "other"

    def _protected_role_reserve(self, role: str, now: float) -> int:
        if self._role_requests.get(role, 0) >= self._role_limits.get(role, 0):
            return 0
        if any(
            now < self._cooldowns.get(other_identity, 0.0)
            for other_identity in self._ROLE_IDENTITIES.get(role, set())
        ):
            return 0
        return max(0, self._identity_reserves.get(role, 0) - self._role_requests.get(role, 0))

    @_synchronized
    def reserve(self, identity: str) -> None:
        now = self._clock()
        deadline = self._cooldowns.get(identity, 0.0)
        if now < deadline:
            self._metrics["cooldown_deferrals"] += 1
            raise RuntimeError("github_api_rate_limited_cooldown_active")
        remaining = self.max_requests - self._requests
        if remaining <= 0:
            self._metrics["budget_exhaustions"] += 1
            raise RuntimeError("github_api_request_budget_exhausted")
        role = self._budget_role(identity)
        identity_limit = self._role_limits.get(role, self._role_limits["other"])
        if self._identity_requests.get(identity, 0) >= identity_limit:
            self._metrics["budget_exhaustions"] += 1
            self._metrics["identity_budget_deferrals"] += 1
            raise RuntimeError("github_api_identity_request_budget_exhausted")
        protected_for_others = sum(
            self._protected_role_reserve(other_role, now)
            for other_role in self._identity_reserves
            if other_role != role
        )
        if remaining <= protected_for_others:
            self._metrics["budget_exhaustions"] += 1
            self._metrics["identity_budget_deferrals"] += 1
            raise RuntimeError("github_api_request_budget_reserved_for_other_identities")
        self._requests += 1
        self._metrics["requests"] += 1
        self._identity_requests[identity] = self._identity_requests.get(identity, 0) + 1
        self._role_requests[role] = self._role_requests.get(role, 0) + 1

    @_synchronized
    def observe_headers(self, identity: str, headers: Any) -> None:
        """Retain only safe rate-limit metadata, never response content or credentials."""
        if not isinstance(identity, str) or not identity.strip() or headers is None:
            return
        observed: dict[str, str | int] = {}
        remaining = headers.get("X-RateLimit-Remaining")
        reset = headers.get("X-RateLimit-Reset")
        retry_after = headers.get("Retry-After")
        if remaining is not None and str(remaining).strip().isdigit():
            observed["rate_limit_remaining"] = int(str(remaining).strip())
        if reset is not None and str(reset).strip().isdigit():
            observed["rate_limit_reset"] = int(str(reset).strip())
        if retry_after is not None:
            safe_retry = "".join(
                char for char in str(retry_after)
                if char.isalnum() or char in " ,:+-"
            )[:64]
            if safe_retry:
                observed["retry_after"] = safe_retry
        if observed:
            observed["observed_at"] = int(self._clock())
            current = self._identity_headers.setdefault(identity, {})
            current.update(observed)

    @_synchronized
    def record_fallback(self, primary_identity: str, secondary_identity: str) -> None:
        self._metrics["publisher_fallbacks"] += 1
        self._publisher_failovers.append({
            "primary": primary_identity,
            "secondary": secondary_identity,
        })

    @_synchronized
    def store(self, identity: str, url: str, payload: Any, headers: Any) -> None:
        key = (identity, url)
        safe_headers = {
            name: str(headers.get(name, ""))
            for name in ("Link", "ETag", "Last-Modified", "X-RateLimit-Remaining", "X-RateLimit-Reset")
            if headers.get(name) is not None
        }
        self._cache[key] = (payload, safe_headers)
        self._cache.move_to_end(key)
        while len(self._cache) > self.max_cache_entries:
            self._cache.popitem(last=False)

    @_synchronized
    def invalidate(self) -> None:
        if self._cache:
            self._cache.clear()
            self._metrics["cache_invalidations"] += 1

    @_synchronized
    def record_rate_limit(self, identity: str, headers: Any) -> float:
        """Record Retry-After/reset as an identity-local cooldown; never sleep."""
        self.observe_headers(identity, headers)
        delay = None
        retry_after = headers.get("Retry-After") if headers is not None else None
        if retry_after:
            try:
                delay = max(0.0, float(retry_after))
            except (TypeError, ValueError):
                try:
                    retry_at = parsedate_to_datetime(str(retry_after))
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    delay = max(0.0, retry_at.timestamp() - self._clock())
                except (TypeError, ValueError, OverflowError):
                    delay = None
        remaining = str(headers.get("X-RateLimit-Remaining", "")).strip() if headers is not None else ""
        reset = str(headers.get("X-RateLimit-Reset", "")).strip() if headers is not None else ""
        if delay is None and remaining == "0" and reset.isdigit():
            delay = max(0.0, float(reset) - self._clock())
        if delay is None:
            delay = 60.0
        delay = min(delay, 604800.0)
        self._cooldowns[identity] = max(self._cooldowns.get(identity, 0.0), self._clock() + delay)
        self._metrics["rate_limit_events"] += 1
        return delay

    @_synchronized
    def load_cooldowns(self, cooldowns: Any) -> None:
        """Restore future epoch deadlines from the private durable state file."""
        if not isinstance(cooldowns, dict):
            return
        now = self._clock()
        for identity, deadline in cooldowns.items():
            if (
                isinstance(identity, str) and identity.strip()
                and isinstance(deadline, (int, float)) and not isinstance(deadline, bool)
                and deadline > now
            ):
                bounded_deadline = min(float(deadline), now + 604800.0)
                self._cooldowns[identity.strip()] = max(
                    self._cooldowns.get(identity.strip(), 0.0), bounded_deadline
                )

    @_synchronized
    def cooldown_snapshot(self) -> dict[str, float]:
        """Return only active, non-secret identity deadlines for persistence."""
        now = self._clock()
        return {
            identity: deadline
            for identity, deadline in self._cooldowns.items()
            if deadline > now
        }

    @_synchronized
    def snapshot(self) -> dict[str, Any]:
        identities = {}
        all_identities = set(self._identity_requests) | set(self._identity_headers) | set(self._cooldowns)
        for identity in sorted(all_identities):
            identities[identity] = {
                "requests": self._identity_requests.get(identity, 0),
                **self._identity_headers.get(identity, {}),
            }
            deadline = self._cooldowns.get(identity)
            if deadline is not None and deadline > self._clock():
                identities[identity]["cooldown_until"] = int(deadline)
        return {
            **self._metrics,
            "request_budget": self.max_requests,
            "requests_remaining_in_budget": max(0, self.max_requests - self._requests),
            "cache_entries": len(self._cache),
            "identity_requests": dict(sorted(self._identity_requests.items())),
            "identity_role_requests": dict(sorted(self._role_requests.items())),
            "identity_role_limits": dict(sorted(self._role_limits.items())),
            "identity_reserves": dict(sorted(self._identity_reserves.items())),
            "identity_reserves_remaining": {
                role: self._protected_role_reserve(role, self._clock())
                for role in sorted(self._identity_reserves)
            },
            "active_identity_cooldowns": sum(
                1 for deadline in self._cooldowns.values() if deadline > self._clock()
            ),
            "identities": identities,
            "publisher_failovers": list(self._publisher_failovers),
        }


def _validated_cooldown_document(document: Any) -> dict[str, Any]:
    """Validate the durable state envelope before it can authorize API probes."""
    if not isinstance(document, dict):
        raise ValueError("unsupported cooldown state document")
    if not document:
        return {}
    if type(document.get("version")) is not int or document.get("version") != 1:
        raise ValueError("unsupported cooldown state version")
    cooldowns = document.get("cooldowns")
    if not isinstance(cooldowns, dict):
        raise ValueError("unsupported cooldown state payload")
    for identity, deadline in cooldowns.items():
        if (
            not isinstance(identity, str) or not identity.strip()
            or isinstance(deadline, bool)
            or not isinstance(deadline, (int, float))
            or not math.isfinite(float(deadline))
        ):
            raise ValueError("malformed cooldown state entry")
    return cooldowns


def restore_cooldowns(state_store, governor: GitHubRequestGovernor) -> str:
    """Restore persisted cooldowns or return a fixed fail-closed diagnostic."""
    if state_store is None:
        return "skipped_no_state_store"
    try:
        document, _ = state_store.load_json_document()
        cooldowns = _validated_cooldown_document(document)
        governor.load_cooldowns(cooldowns)
        return "loaded"
    except ValueError:
        return "unsupported_state_schema"
    except Exception as exc:  # noqa: BLE001 - expose only a fixed exception category
        return f"failed_{type(exc).__name__}"


def persist_cooldown_state(state_store, governor: GitHubRequestGovernor) -> str:
    """CAS-persist active identity cooldowns for the next coordinator cycle."""
    if state_store is None:
        return "skipped_no_state_store"

    def merge_deadlines(document):
        current = _validated_cooldown_document(document)
        merged = {}
        now = governor._clock()
        for identity, deadline in current.items():
            if deadline > now:
                merged[identity.strip()] = min(float(deadline), now + 604800.0)
        for identity, deadline in governor.cooldown_snapshot().items():
            merged[identity] = max(merged.get(identity, 0.0), float(deadline))
        return merged

    try:
        document, blob_sha = state_store.load_json_document()
        existing = _validated_cooldown_document(document)
        merged = merge_deadlines(document)
        if document.get("version") == 1 and existing == merged:
            return "unchanged"
        for _ in range(3):
            try:
                state_store.save_json_document({
                    "version": 1,
                    "cooldowns": merged,
                    "updated_at": int(governor._clock()),
                }, blob_sha)
                return "saved"
            except Exception as exc:  # noqa: BLE001 - bounded CAS conflict recovery
                if type(exc).__name__ != "LedgerConflictError" and "HTTP 422" not in str(exc):
                    return f"failed_{type(exc).__name__}"
                document, blob_sha = state_store.load_json_document()
                existing = _validated_cooldown_document(document)
                merged = merge_deadlines(document)
        return "conflict_after_bounded_retries"
    except ValueError:
        return "unsupported_state_schema"
    except Exception as exc:  # noqa: BLE001 - expose only a fixed exception category
        return f"failed_{type(exc).__name__}"
