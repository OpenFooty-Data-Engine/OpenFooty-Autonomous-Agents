"""No-network provider preflight; reports names only and never prints credentials."""
from __future__ import annotations

import json
import os
from typing import Mapping


DATA_POLICY_CONFIRMATION_ENV = {
    "nvidia": "NVIDIA_FREE_DATA_POLICY_CONFIRMED",
}
PROVIDER_REQUIREMENTS = {
    "gemini": ("GEMINI_API_KEY", "GEMINI_FREE_MODELS", "GEMINI_ZERO_COST_CONFIRMED"),
    "cloudflare": (
        "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID",
        "CLOUDFLARE_MODEL", "CLOUDFLARE_ZERO_COST_CONFIRMED",
    ),
    # NVIDIA NIM is a candidate only after both the zero-cost and the data
    # policy attestations are present, and only for an allowlisted free model.
    "nvidia": (
        "NVIDIA_API_KEY", "NVIDIA_FREE_MODELS", "NVIDIA_ZERO_COST_CONFIRMED",
        DATA_POLICY_CONFIRMATION_ENV["nvidia"],
    ),
    # Anonymous Kilo access needs no API key; both attestations are required.
    "kilo": ("KILO_FREE_ZERO_COST_CONFIRMED", "KILO_FREE_DATA_POLICY_CONFIRMED"),
    # OpenHands is an agent runtime, not a chat model: it runs one bounded
    # conversation per task and is never a reviewer lane.
    "openhands": ("OPENHANDS_API_KEY", "OPENHANDS_ZERO_COST_CONFIRMED"),
    # Free-tier gateways. The model must come from the owner's explicit
    # *_FREE_MODELS allowlist, so a paid model ID is never selected.
    "openrouter": (
        "OPENROUTER_API_KEY", "OPENROUTER_FREE_MODELS", "OPENROUTER_ZERO_COST_CONFIRMED",
    ),
    "runcrate": (
        "RUNCRATE_API_KEY", "RUNCRATE_FREE_MODELS", "RUNCRATE_ZERO_COST_CONFIRMED",
    ),
    "ai_gateway": (
        "AI_GATEWAY_BASE_URL", "AI_GATEWAY_FREE_MODELS", "AI_GATEWAY_ZERO_COST_CONFIRMED",
    ),
}
FREE_MODEL_ALLOWLIST_ENV = {
    "nvidia": "NVIDIA_FREE_MODELS",
    "openrouter": "OPENROUTER_FREE_MODELS",
    "runcrate": "RUNCRATE_FREE_MODELS",
    "ai_gateway": "AI_GATEWAY_FREE_MODELS",
}
FREE_MODEL_ENV = {
    "nvidia": "NVIDIA_MODEL",
    "openrouter": "OPENROUTER_MODEL",
    "runcrate": "RUNCRATE_MODEL",
    "ai_gateway": "AI_GATEWAY_MODEL",
}
# Providers whose route is keyless; never require a *_API_KEY for these.
NO_KEY_REQUIRED_PROVIDERS = frozenset({"kilo", "ovhcloud", "llm7", "pollinations", "ai_gateway"})
DISABLED_PROVIDERS = ("kimi_direct", "deepseek_direct", "zai")


def _free_models(values: Mapping[str, str], provider: str) -> list[str]:
    raw = values.get(FREE_MODEL_ALLOWLIST_ENV[provider], "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def inspect_provider_readiness(environ: Mapping[str, str] | None = None) -> dict:
    """Return readiness metadata without exposing values or making network calls."""
    values = os.environ if environ is None else environ
    providers = {}
    for provider, required in PROVIDER_REQUIREMENTS.items():
        missing = []
        for name in required:
            if name.endswith("_API_KEY") and provider in NO_KEY_REQUIRED_PROVIDERS:
                continue
            value = values.get(name, "")
            if not isinstance(value, str) or not value.strip():
                missing.append(name)
            elif name.endswith("_CONFIRMED") and value.strip().lower() != "true":
                missing.append(name)
        selected_model: str | None = None
        if provider == "kilo":
            selected_model = values.get("KILO_FREE_MODEL", "").strip() or "recursive/flint-v1.1:free"
            if selected_model != "recursive/flint-v1.1:free":
                missing.append("KILO_FREE_MODEL_NOT_ALLOWLISTED")
        elif provider in FREE_MODEL_ALLOWLIST_ENV:
            allowlist = _free_models(values, provider)
            selected_model = (
                values.get(FREE_MODEL_ENV[provider], "").strip()
                or (allowlist[0] if allowlist else "")
            )
            if allowlist and selected_model not in allowlist:
                missing.append(f"{provider.upper()}_FREE_MODEL_NOT_ALLOWLISTED")
            if provider == "openrouter" and selected_model and not selected_model.endswith(":free"):
                missing.append("OPENROUTER_MODEL_NOT_FREE")
        providers[provider] = {
            "ready": not missing,
            "missing_or_unconfirmed": missing,
        }
        if selected_model is not None:
            providers[provider]["selected_model"] = selected_model
    for provider in DISABLED_PROVIDERS:
        providers[provider] = {
            "ready": False,
            "missing_or_unconfirmed": ["disabled_by_zero_cost_policy"],
        }
    ready = sorted(name for name, item in providers.items() if item["ready"])
    return {
        "network_requests_made": False,
        "credentials_printed": False,
        "ready_providers": ready,
        "ready_count": len(ready),
        "providers": providers,
        # This preflight is intentionally no-network: these are owner attestations,
        # not proof of the provider account's billing tier or free entitlement.
        "account_entitlement_verified": False,
        "paid_overage_state_verified": False,
        "verification_scope": "environment configuration and owner confirmation only; provider plan, account entitlement and paid-overage settings are not queried",
        "message": (
            "At least one provider is configured and owner-attested; this no-network check does not verify account entitlement, billing tier, or paid-overage state."
            if ready else
            "No provider is configured and owner-attested. Verify free entitlement and disabled paid overages at provider-account level before enabling."
        ),
    }


def main() -> int:
    print(json.dumps(inspect_provider_readiness(), sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
