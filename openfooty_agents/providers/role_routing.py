"""Role-specific provider preference lists for quota-aware model selection.

These are routing preferences, not guarantees of provider access, free usage,
model quality, or remaining quota. Operators can override them in deployment
configuration; all fallback semantics remain in providers.http_adapters.
"""
from __future__ import annotations

from openfooty_agents.contracts.role_contract import Role

ROLE_PROVIDER_ORDER: dict[Role, tuple[str, ...]] = {
    # DeepSeek is the default engineering/coding option; Kimi is the first
    # alternate for implementation tasks when DeepSeek is unavailable.
    Role.ENGINEERING: ("deepseek", "kimi", "groq", "gemini", "cloudflare", "nvidia", "zai"),
    # Kimi is preferred for evidence synthesis; Gemini and DeepSeek provide
    # independent fallbacks for structured review work.
    Role.EVIDENCE_REVIEW: ("kimi", "gemini", "deepseek", "groq", "cloudflare", "nvidia", "zai"),
    # Keep the auditor's first choice distinct from the engineering default.
    Role.AUDITOR: ("gemini", "kimi", "deepseek", "groq", "cloudflare", "nvidia", "zai"),
}


def providers_for_role(role: Role | str) -> tuple[str, ...]:
    """Return the configured preference order; unknown roles fail closed."""
    try:
        normalized = Role(role)
    except (TypeError, ValueError):
        raise ValueError("Unknown agent role") from None
    return ROLE_PROVIDER_ORDER[normalized]
