"""Role-specific routing restricted to the currently approved $0 providers.

NVIDIA is a candidate provider: it is only used after its account endpoint,
free entitlement, zero-cost attestation and free-data-policy attestation are
verified. Unapproved providers are excluded.
"""
from __future__ import annotations

import os

from openfooty_agents.contracts.role_contract import Role

# Shared last-resort order for every role. NVIDIA leads because it is the
# current free-tier candidate under evaluation; Gemini and Cloudflare remain.
# The free gateways trail the verified routes and are only usable after their
# zero-cost attestation and free-model allowlist are configured.
FREE_PROVIDER_FALLBACKS: tuple[str, ...] = (
    "nvidia", "gemini", "cloudflare",
    "openrouter", "runcrate", "ai_gateway",
)


def _role_order(*preferred: str) -> tuple[str, ...]:
    return preferred + tuple(p for p in FREE_PROVIDER_FALLBACKS if p not in preferred)


# Preferences are not a guarantee of current free quota. Each exact
# account/model still must pass its runtime zero-cost and data-policy checks.
ROLE_PROVIDER_ORDER: dict[Role, tuple[str, ...]] = {
    Role.COORDINATOR: _role_order("gemini", "cloudflare"),
    Role.ENGINEERING: _role_order("gemini", "cloudflare"),
    Role.ENGINEERING2: _role_order("gemini", "cloudflare"),
    Role.EVIDENCE_REVIEW: _role_order("cloudflare", "gemini"),
    Role.AUDITOR: _role_order("cloudflare", "gemini"),
    Role.TESTING_RECOVERY: _role_order("cloudflare", "gemini"),
    Role.E2E_READINESS: _role_order("gemini", "cloudflare"),
    Role.DATA_VALIDATION: _role_order("cloudflare", "gemini"),
    Role.RESEARCH_DOCS: _role_order("gemini", "cloudflare"),
    Role.DATA_COMPLETION: _role_order("gemini", "cloudflare"),
}


def providers_for_role(role: Role | str) -> tuple[str, ...]:
    """Return an approved provider preference order; unknown roles fail closed."""
    try:
        normalized = Role(role)
    except (TypeError, ValueError):
        raise ValueError("Unknown agent role") from None
    default_order = ROLE_PROVIDER_ORDER[normalized]
    override = os.environ.get(
        f"OPENFOOTY_{normalized.value.upper()}_PROVIDER_ORDER", "",
    ).strip()
    if not override:
        return default_order
    requested = tuple(dict.fromkeys(
        provider.strip().lower() for provider in override.split(",")
        if provider.strip()
    ))
    if not requested or any(provider not in default_order for provider in requested):
        raise ValueError("Role provider override includes an unapproved provider")
    return requested
