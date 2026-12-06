"""Role-specific routing restricted to providers eligible for the $0 policy.

Kimi and DeepSeek direct API endpoints are pay-as-you-go. Their adapters may
exist for compatibility, but direct endpoints are deliberately excluded from
the production role routes. A model family can be enabled only through a
separately verified free-tier host.
"""
from __future__ import annotations

from openfooty_agents.contracts.role_contract import Role

# These are provider preferences, not a guarantee of current free quota.
# Each account/model must pass the runtime free-tier and quota checks.
ROLE_PROVIDER_ORDER: dict[Role, tuple[str, ...]] = {
    Role.COORDINATOR: ("gemini", "cloudflare", "nvidia", "groq"),
    Role.ENGINEERING: ("nvidia", "groq", "gemini", "cloudflare"),
    Role.EVIDENCE_REVIEW: ("gemini", "groq", "nvidia", "cloudflare"),
    Role.AUDITOR: ("cloudflare", "gemini", "nvidia", "groq"),
    Role.TESTING_RECOVERY: ("groq", "gemini", "nvidia", "cloudflare"),
    Role.E2E_READINESS: ("nvidia", "gemini", "groq", "cloudflare"),
    Role.DATA_VALIDATION: ("groq", "cloudflare", "gemini", "nvidia"),
    Role.RESEARCH_DOCS: ("gemini", "cloudflare", "groq", "nvidia"),
}


def providers_for_role(role: Role | str) -> tuple[str, ...]:
    """Return the $0-eligible provider preference order; unknown roles fail closed."""
    try:
        normalized = Role(role)
    except (TypeError, ValueError):
        raise ValueError("Unknown agent role") from None
    return ROLE_PROVIDER_ORDER[normalized]
