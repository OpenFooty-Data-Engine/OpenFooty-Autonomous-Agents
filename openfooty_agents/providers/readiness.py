"""No-network provider preflight; reports names only and never prints credentials."""
from __future__ import annotations

import json
import os
from typing import Mapping


PROVIDER_REQUIREMENTS = {
    "gemini": ("GEMINI_API_KEY", "GEMINI_FREE_MODELS", "GEMINI_ZERO_COST_CONFIRMED"),
    "cloudflare": (
        "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID",
        "CLOUDFLARE_MODEL", "CLOUDFLARE_ZERO_COST_CONFIRMED",
    ),
    "openrouter": ("OPENROUTER_API_KEY", "OPENROUTER_MODEL", "OPENROUTER_ZERO_COST_CONFIRMED"),
}
DISABLED_PROVIDERS = ("nvidia", "kimi_direct", "deepseek_direct", "zai")


def inspect_provider_readiness(environ: Mapping[str, str] | None = None) -> dict:
    """Return readiness metadata without exposing values or making network calls."""
    values = os.environ if environ is None else environ
    providers = {}
    for provider, required in PROVIDER_REQUIREMENTS.items():
        missing = []
        for name in required:
            value = values.get(name, "")
            if not isinstance(value, str) or not value.strip():
                missing.append(name)
        confirmation = required[-1]
        if values.get(confirmation, "").strip().lower() != "true" and confirmation not in missing:
            missing.append(confirmation)
        providers[provider] = {
            "ready": not missing,
            "missing_or_unconfirmed": missing,
        }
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
