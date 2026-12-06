"""No-network provider preflight; reports names only and never prints credentials."""
from __future__ import annotations

import json
import os
from typing import Mapping


PROVIDER_REQUIREMENTS = {
    "gemini": ("GEMINI_API_KEY", "GEMINI_FREE_MODELS", "GEMINI_ZERO_COST_CONFIRMED"),
    "nvidia": ("NVIDIA_API_KEY", "NVIDIA_MODEL", "NVIDIA_ZERO_COST_CONFIRMED"),
    "groq": ("GROQ_API_KEY", "GROQ_MODEL", "GROQ_ZERO_COST_CONFIRMED"),
    "cloudflare": (
        "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID",
        "CLOUDFLARE_MODEL", "CLOUDFLARE_ZERO_COST_CONFIRMED",
    ),
}
DISABLED_PROVIDERS = ("kimi_direct", "deepseek_direct", "zai")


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
        "message": (
            "At least one provider has all required configuration and an explicit zero-cost confirmation."
            if ready else
            "No provider is enabled. Add credentials only after verifying free entitlement and disabling paid overages."
        ),
    }


def main() -> int:
    print(json.dumps(inspect_provider_readiness(), sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
