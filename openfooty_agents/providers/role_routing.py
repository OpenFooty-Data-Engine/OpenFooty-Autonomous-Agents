"""Role-specific routing restricted to providers eligible for the $0 policy.

Direct Kimi/DeepSeek and unverified Z.ai endpoints are excluded. Groq has been
removed from the provider roster. Cloudflare Workers AI, Gemini, and NVIDIA
remain candidates only when the exact account/model free allowance is verified.
"""
from __future__ import annotations

from openfooty_agents.contracts.role_contract import Role

# Preferences are not a guarantee of current free quota. Every account/model
# must pass runtime readiness and zero-cost checks before a request is sent.
ROLE_PROVIDER_ORDER: dict[Role, tuple[str, ...]] = {
    Role.COORDINATOR: ("gemini", "cloudflare", "nvidia"),
    Role.ENGINEERING: ("nvidia", "cloudflare", "gemini"),
    Role.EVIDENCE_REVIEW: ("gemini", "cloudflare", "nvidia"),
    Role.AUDITOR: ("cloudflare", "gemini", "nvidia"),
    Role.TESTING_RECOVERY: ("cloudflare", "gemini", "nvidia"),
    Role.E2E_READINESS: ("nvidia", "gemini", "cloudflare"),
    Role.DATA_VALIDATION: ("cloudflare", "gemini", "nvidia"),
    Role.RESEARCH_DOCS: ("gemini", "cloudflare", "nvidia"),
}


def providers_for_role(role: Role | str) -> tuple[str, ...]:
    """Return the $0-eligible provider preference order; unknown roles fail closed."""
    try:
        normalized = Role(role)
    except (TypeError, ValueError):
        raise ValueError("Unknown agent role") from None
    return ROLE_PROVIDER_ORDER[normalized]
