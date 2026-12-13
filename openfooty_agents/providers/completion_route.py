"""Scheduled completion-investigation route: Gemini generateContent + grounding."""

from __future__ import annotations

from typing import Any, Callable

from openfooty_agents.providers.gemini_model_router import (
    GitHubQuotaLedger,
    generate_gemini_with_model_fallback,
)

COMPLETION_TASK = "completion_investigation"

# Gemini responseSchema uses uppercase primitive type names.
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


def build_grounded_investigator(
    *,
    ledger=None,
    timeout_seconds: int = 45,
    max_tokens: int = 1024,
    preferred_model: str | None = None,
) -> Callable[[str], Any]:
    """Return a callable that runs the scheduled grounding route for one prompt."""
    quota_ledger = ledger if ledger is not None else GitHubQuotaLedger()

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
