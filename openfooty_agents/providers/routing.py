"""Provider-neutral fallback decisions with explicit quota and retry semantics."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Iterable


class FailureKind(str, Enum):
    TRANSIENT = "transient"
    QUOTA_EXHAUSTED = "quota_exhausted"
    COOLDOWN = "cooldown"
    CONFIGURATION = "configuration"
    INVALID_OUTPUT = "invalid_output"
    REFUSAL = "refusal"
    PERMISSION = "permission"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ProviderAttempt:
    provider: str
    attempt: int


@dataclass(frozen=True)
class RoutingDecision:
    provider: str | None
    attempt: int | None
    terminal: bool
    reason: str


_QUOTA_TOKENS = (
    "daily quota", "daily free allocation", "quota exhausted",
    "requests per day", "perday", "rpd",
)
_REFUSAL_TOKENS = ("refusal", "safety policy", "blocked by safety")
_PERMISSION_TOKENS = (
    "permission denied", "unauthorized", "forbidden",
    "public api endpoints access", "hosted inference access",
)
_RATE_LIMIT_TOKENS = ("rate limit", "too many requests", "resource exhausted")
_CONFIGURATION_TOKENS = ("invalid api key", "model not found", "not configured")
_INVALID_OUTPUT_TOKENS = ("invalid json", "schema validation", "malformed output")
_TRANSIENT_TOKENS = ("timeout", "temporarily unavailable", "connection reset")


def _mentions(text: str, tokens: tuple[str, ...]) -> bool:
    return any(token in text for token in tokens)


def classify_failure(status_code: int | None = None, message: str = "") -> FailureKind:
    """Classify failures conservatively; unknown failures are never retried blindly.

    A transport code decides before any message text, because providers reuse the
    same words for different conditions. Text is consulted only when the code
    cannot decide on its own, or to split the two meanings a single code carries:

    - 403 means access denial for one provider and rate limiting for another, so
      quota and rate-limit wording break the tie;
    - 429 means either an exhausted daily allowance or a short burst limit;
    - 400 means either a malformed request or model output that failed the
      schema, and only the second one is worth a corrective retry.
    """
    text = (message or "").casefold()
    quota_text = _mentions(text, _QUOTA_TOKENS)
    rate_limit_text = _mentions(text, _RATE_LIMIT_TOKENS)

    if status_code == 402:
        return FailureKind.QUOTA_EXHAUSTED
    if status_code in (408, 425, 500, 502, 503, 504):
        return FailureKind.TRANSIENT
    if status_code in (401, 410):
        return FailureKind.PERMISSION
    if status_code == 403:
        if quota_text:
            return FailureKind.QUOTA_EXHAUSTED
        if rate_limit_text:
            return FailureKind.TRANSIENT
        return FailureKind.PERMISSION
    if status_code == 429:
        return FailureKind.QUOTA_EXHAUSTED if quota_text else FailureKind.TRANSIENT
    if status_code == 400:
        if _mentions(text, _REFUSAL_TOKENS):
            return FailureKind.REFUSAL
        if _mentions(text, _INVALID_OUTPUT_TOKENS):
            return FailureKind.INVALID_OUTPUT
        return FailureKind.CONFIGURATION
    if status_code == 404:
        return FailureKind.CONFIGURATION

    if _mentions(text, _REFUSAL_TOKENS):
        return FailureKind.REFUSAL
    if quota_text:
        return FailureKind.QUOTA_EXHAUSTED
    if _mentions(text, _PERMISSION_TOKENS):
        return FailureKind.PERMISSION
    if rate_limit_text:
        return FailureKind.TRANSIENT
    # Configuration wording outranks transient wording: a provider that is not
    # configured keeps failing, so it must be skipped instead of retried.
    if _mentions(text, _CONFIGURATION_TOKENS):
        return FailureKind.CONFIGURATION
    if _mentions(text, _INVALID_OUTPUT_TOKENS):
        return FailureKind.INVALID_OUTPUT
    if _mentions(text, _TRANSIENT_TOKENS):
        return FailureKind.TRANSIENT
    return FailureKind.UNKNOWN


def choose_next(
    providers: Iterable[str],
    current_provider: str,
    failure: FailureKind | str,
    current_attempt: int,
    attempts_by_provider: dict[str, int] | None = None,
    max_transient_attempts: int = 2,
    max_format_attempts: int = 2,
) -> RoutingDecision:
    """Choose bounded retries and explicit-provider fallback.

    Provider-specific authentication/permission/configuration failures skip that
    provider and may use the next explicitly configured provider. This does not
    retry or bypass the failed provider's access controls. Safety refusals and
    unknown failures remain terminal.
    """
    ordered = tuple(dict.fromkeys(p.strip() for p in providers if isinstance(p, str) and p.strip()))
    if current_provider not in ordered:
        return RoutingDecision(None, None, True, "current provider is not in configured allowlist")
    if isinstance(current_attempt, bool) or current_attempt < 1:
        return RoutingDecision(None, None, True, "invalid attempt counter")
    try:
        kind = FailureKind(failure)
    except (TypeError, ValueError):
        kind = FailureKind.UNKNOWN

    attempts = dict(attempts_by_provider or {})
    attempts[current_provider] = max(attempts.get(current_provider, 0), current_attempt)

    if kind is FailureKind.REFUSAL:
        return RoutingDecision(None, None, True, "refusal is terminal; do not route around safety")
    if kind is FailureKind.UNKNOWN:
        return RoutingDecision(None, None, True, "unknown failure requires operator diagnosis")

    if kind is FailureKind.COOLDOWN:
        current_index = ordered.index(current_provider)
        for provider in ordered[current_index + 1:]:
            if attempts.get(provider, 0) == 0:
                return RoutingDecision(provider, 1, False, "fallback while current provider is cooling down")
        return RoutingDecision(None, None, True, "all configured providers are unavailable or cooling down")

    if kind is FailureKind.TRANSIENT and current_attempt < max_transient_attempts:
        return RoutingDecision(current_provider, current_attempt + 1, False, "bounded transient retry")
    if kind is FailureKind.INVALID_OUTPUT and current_attempt < max_format_attempts:
        return RoutingDecision(current_provider, current_attempt + 1, False, "bounded corrective-format retry")

    current_index = ordered.index(current_provider)
    for provider in ordered[current_index + 1:]:
        if attempts.get(provider, 0) == 0:
            return RoutingDecision(provider, 1, False, f"fallback after {kind.value}")
    return RoutingDecision(None, None, True, f"no untried configured fallback remains after {kind.value}")
