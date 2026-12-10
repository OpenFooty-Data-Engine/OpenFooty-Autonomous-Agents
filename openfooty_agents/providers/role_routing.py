"""Role-specific routing restricted to the currently approved $0 providers.

NVIDIA is deliberately dormant until its account endpoint and free entitlement
are independently verified. Groq and other unapproved providers are excluded.
"""
from __future__ import annotations

import os

from openfooty_agents.contracts.role_contract import Role

# The only providers currently eligible for routing are Gemini and Cloudflare.
# Each exact account/model still must pass its runtime zero-cost checks.
ROLE_PROVIDER_ORDER: dict[Role, tuple[str, ...]] = {
    Role.COORDINATOR: ("gemini", "cloudflare"),
    Role.ENGINEERING: ("gemini", "cloudflare"),
    Role.ENGINEERING2: ("gemini", "cloudflare"),
    Role.EVIDENCE_REVIEW: ("gemini", "cloudflare"),
    Role.AUDITOR: ("cloudflare", "gemini"),
    Role.TESTING_RECOVERY: ("cloudflare", "gemini"),
    Role.E2E_READINESS: ("gemini", "cloudflare"),
    Role.DATA_VALIDATION: ("cloudflare", "gemini"),
    Role.RESEARCH_DOCS: ("gemini", "cloudflare"),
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
