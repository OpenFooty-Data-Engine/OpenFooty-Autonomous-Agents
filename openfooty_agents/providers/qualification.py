"""Enumerate the exact `$0` model each provider is allowed to serve.

The nightly capability matrix uses this to make one bounded call per
``(provider, model)`` pair. A provider that is not configured is reported as
``skipped``, which is not a pass: only a configured model that answers with a
schema-valid review counts as qualified.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Mapping

from openfooty_agents.providers.gemini_model_router import configured_free_models
from openfooty_agents.providers.readiness import inspect_provider_readiness

ROSTER_PATH = Path(__file__).resolve().parents[2] / "config" / "agent_roster.json"

# Providers whose `$0` models come from an owner-maintained comma list.
_ALLOWLIST_ENV = {
    "gemini": "GEMINI_FREE_MODELS",
    "nvidia": "NVIDIA_FREE_MODELS",
    "openrouter": "OPENROUTER_FREE_MODELS",
    "runcrate": "RUNCRATE_FREE_MODELS",
    "ai_gateway": "AI_GATEWAY_FREE_MODELS",
}
# Providers that serve exactly one configured model.
_SINGLE_MODEL_ENV = {
    "kilo": "KILO_FREE_MODEL",
}
PROVIDERS = ("gemini", "cloudflare", "nvidia", "kilo", "openrouter", "runcrate", "ai_gateway")


def _split(raw: str | None) -> tuple[str, ...]:
    if not isinstance(raw, str):
        return ()
    return tuple(dict.fromkeys(item.strip() for item in raw.split(",") if item.strip()))


def _cloudflare_models(roster: Mapping) -> tuple[str, ...]:
    entries = ((roster.get("providers") or {}).get("cloudflare") or {}).get("free_models") or []
    return tuple(
        entry["model_id"] for entry in entries
        if isinstance(entry, dict) and entry.get("model_id")
    )


def models_for_provider(
    provider: str,
    *,
    environ: Mapping[str, str] | None = None,
    roster: Mapping | None = None,
) -> tuple[str, ...]:
    """Return the exact `$0` models this provider may serve."""
    values = os.environ if environ is None else environ
    if provider == "gemini":
        return configured_free_models(dict(values))
    if provider == "cloudflare":
        payload = roster if roster is not None else json.loads(ROSTER_PATH.read_text(encoding="utf-8"))
        return _cloudflare_models(payload)
    if provider in _SINGLE_MODEL_ENV:
        return _split(values.get(_SINGLE_MODEL_ENV[provider]))
    if provider in _ALLOWLIST_ENV:
        return _split(values.get(_ALLOWLIST_ENV[provider]))
    return ()


def qualification_pairs(environ: Mapping[str, str] | None = None) -> list[dict]:
    """Return one entry per provider, carrying its configured `$0` models.

    ``configured`` is decided by the readiness preflight, so an unconfigured
    provider still appears in the matrix as ``skipped`` instead of vanishing.
    """
    values = os.environ if environ is None else environ
    report = inspect_provider_readiness(values)["providers"]
    pairs: list[dict] = []
    for provider in PROVIDERS:
        models = models_for_provider(provider, environ=values)
        configured = bool(report.get(provider, {}).get("ready")) and bool(models)
        if configured:
            reason = ""
        elif report.get(provider, {}).get("ready"):
            reason = "no_zero_cost_models"
        else:
            reason = "not_configured"
        pairs.append({
            "provider": provider,
            "models": list(models),
            "configured": configured,
            "reason": reason,
        })
    return pairs


def capability_matrix(environ: Mapping[str, str] | None = None) -> list[dict]:
    """Flatten the pairs into one job per model, plus one skipped job per bare provider."""
    jobs: list[dict] = []
    for entry in qualification_pairs(environ):
        if not entry["models"]:
            jobs.append({
                "provider": entry["provider"], "model": "",
                "configured": False, "reason": entry["reason"],
            })
            continue
        for model in entry["models"]:
            jobs.append({
                "provider": entry["provider"], "model": model,
                "configured": entry["configured"], "reason": entry["reason"],
            })
    return jobs
