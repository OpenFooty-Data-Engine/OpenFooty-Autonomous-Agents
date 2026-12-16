"""Provider-independent completion investigation route.

The engine discovers and verifies evidence first. This route only asks a free
model to interpret that evidence. Gemini is the primary investigator but is
called through ordinary generateContent, without Google Search grounding.
Cloudflare, Kilo and OpenRouter are explicit free fallbacks; no paid provider or
paid fallback is ever added by this module.
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable, Iterable, Mapping

from openfooty_agents.providers.gemini_model_router import (
    GitHubQuotaLedger,
    QuotaLedger,
    generate_gemini_with_model_fallback,
)
from openfooty_agents.providers.http_adapters import (
    ProviderError,
    generate,
    load_provider_config,
)
from openfooty_agents.providers.provider_quota import quota_ledger_from_environment
from openfooty_agents.providers.routing import FailureKind

COMPLETION_TASK = "completion_investigation"

# Evidence-first response. The model selects one supplied evidence_id and a
# value. It is never allowed to return its own source URL or quote.
EVIDENCE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "proposed_value": {"type": "STRING"},
        "evidence_id": {"type": "STRING"},
        "confidence": {"type": "NUMBER"},
        "adjudication": {
            "type": "OBJECT",
            "properties": {
                "evidence_ids": {"type": "ARRAY", "items": {"type": "STRING"}},
                "reason": {"type": "STRING"},
            },
        },
    },
    "required": ["proposed_value", "evidence_id", "confidence"],
}

# Backwards-compatible schema for callers that still use the legacy
# model-cited path. The scheduled workflow uses EVIDENCE_RESPONSE_SCHEMA.
COMPLETION_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "proposed_value": {"type": "STRING"},
        "source_url": {"type": "STRING"},
        "retrieved_at_utc": {"type": "STRING"},
        "quoted_evidence": {"type": "STRING"},
        "confidence": {"type": "NUMBER"},
        "adjudication": {
            "type": "OBJECT",
            "properties": {
                "sources": {"type": "ARRAY", "items": {"type": "STRING"}},
                "reason": {"type": "STRING"},
            },
        },
    },
    "required": [
        "proposed_value", "source_url", "retrieved_at_utc",
        "quoted_evidence", "confidence",
    ],
}

FREE_INVESTIGATOR_ORDER = ("gemini", "cloudflare", "kilo", "openrouter")


def _json_object(text: str) -> bool:
    value = str(text or "").strip()
    if value.startswith("```"):
        lines = value.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        value = "\n".join(lines).strip()
    try:
        return isinstance(json.loads(value), dict)
    except json.JSONDecodeError:
        start, end = value.find("{"), value.rfind("}")
        if start < 0 or end <= start:
            return False
        try:
            return isinstance(json.loads(value[start:end + 1]), dict)
        except json.JSONDecodeError:
            return False


def _validate_model_overrides(
    ordered: tuple[str, ...],
    model_overrides: Mapping[str, str] | None,
) -> None:
    for provider, raw_model in (model_overrides or {}).items():
        name = provider.strip().lower()
        model = str(raw_model).strip()
        if name not in ordered:
            raise ValueError(f"{name} is not an enabled free investigator provider")
        if not model:
            raise ValueError(f"{name} has an empty pinned model")
        lowered = model.lower()
        if "live" in lowered or "paid" in lowered:
            raise ValueError(f"{name} cannot use a live or paid model: {model}")
        if name == "kilo" and model != "recursive/flint-v1.1:free":
            raise ValueError("kilo must use its anonymous free model")
        if name == "openrouter" and not lowered.endswith(":free"):
            raise ValueError("openrouter must use a :free model")
        if name == "cloudflare" and not model.startswith("@cf/"):
            raise ValueError("cloudflare must use a Workers AI @cf/ model")


def _default_quota_ledger():
    store = os.environ.get("GEMINI_QUOTA_LEDGER_STORE", "file").strip().lower()
    if store == "github" and os.environ.get("GITHUB_TOKEN", "").strip():
        return GitHubQuotaLedger()
    return QuotaLedger(
        os.environ.get("GEMINI_QUOTA_LEDGER_PATH", "completion-run/gemini-quota-ledger.json")
    )


def build_evidence_investigator(
    *,
    ledger=None,
    timeout_seconds: int = 45,
    max_tokens: int = 1024,
    preferred_model: str | None = None,
    providers: Iterable[str] = FREE_INVESTIGATOR_ORDER,
    model_overrides: Mapping[str, str] | None = None,
    provider_quota=None,
) -> Callable[[str], Any]:
    """Return an evidence-first investigator using only explicit free routes."""
    ordered = tuple(
        provider.strip().lower() for provider in providers
        if provider.strip().lower() in FREE_INVESTIGATOR_ORDER
    )
    if not ordered:
        raise ValueError("At least one free investigator provider is required")
    _validate_model_overrides(ordered, model_overrides)
    quota_ledger = ledger if ledger is not None else _default_quota_ledger()
    provider_quota = (
        provider_quota
        if provider_quota is not None
        else quota_ledger_from_environment()
    )

    def investigate(prompt: str):
        last_error: ProviderError | None = None
        for provider in ordered:
            if provider_quota is not None:
                status = provider_quota.status(provider)
                if not status["available"]:
                    if last_error is None or last_error.kind is FailureKind.CONFIGURATION:
                        last_error = ProviderError(
                            provider,
                            FailureKind.QUOTA_EXHAUSTED
                            if status["quota_exhausted"] else FailureKind.COOLDOWN,
                            retry_after_seconds=status["retry_after_seconds"] or None,
                            daily_quota_exhausted=status["quota_exhausted"],
                        )
                    continue
            try:
                if provider == "gemini":
                    response = generate_gemini_with_model_fallback(
                        COMPLETION_TASK,
                        prompt,
                        ledger=quota_ledger,
                        timeout_seconds=timeout_seconds,
                        max_tokens=max_tokens,
                        response_mime_type="application/json",
                        response_schema=EVIDENCE_RESPONSE_SCHEMA,
                        preferred_model=preferred_model,
                        grounding=False,
                    )
                else:
                    config = load_provider_config(provider)
                    pinned = (model_overrides or {}).get(provider)
                    if pinned:
                        from dataclasses import replace
                        config = replace(config, model=pinned)
                    response = generate(
                        provider,
                        prompt,
                        config=config,
                        timeout_seconds=timeout_seconds,
                        max_tokens=max_tokens,
                        response_mime_type="application/json",
                        response_schema=EVIDENCE_RESPONSE_SCHEMA,
                    )
            except ProviderError as exc:
                # A later unconfigured provider must not hide the failure that
                # actually stopped the primary provider (quota, cooldown, ...).
                if last_error is None or last_error.kind is FailureKind.CONFIGURATION:
                    last_error = exc
                if provider_quota is not None:
                    provider_quota.record_failure(
                        provider,
                        outcome=exc.kind.value,
                        retry_after_seconds=exc.retry_after_seconds,
                    )
                continue
            if _json_object(getattr(response, "text", "")):
                if provider_quota is not None:
                    provider_quota.record_success(provider)
                return response
            if provider_quota is not None:
                provider_quota.record_failure(provider, outcome="invalid_output")
            if last_error is None or last_error.kind is FailureKind.CONFIGURATION:
                last_error = ProviderError(provider, FailureKind.INVALID_OUTPUT)
        if last_error is not None:
            raise last_error
        raise ProviderError("investigation", FailureKind.CONFIGURATION)

    return investigate


def build_grounded_investigator(
    *,
    ledger=None,
    timeout_seconds: int = 45,
    max_tokens: int = 1024,
    preferred_model: str | None = None,
) -> Callable[[str], Any]:
    """Legacy grounding route retained for compatibility only.

    The scheduled completion workflow must use build_evidence_investigator.
    """
    quota_ledger = ledger if ledger is not None else _default_quota_ledger()

    def investigate(prompt: str):
        return generate_gemini_with_model_fallback(
            COMPLETION_TASK,
            prompt,
            ledger=quota_ledger,
            timeout_seconds=timeout_seconds,
            max_tokens=max_tokens,
            response_mime_type="application/json",
            response_schema=COMPLETION_RESPONSE_SCHEMA,
            preferred_model=preferred_model,
            grounding=True,
        )

    return investigate
