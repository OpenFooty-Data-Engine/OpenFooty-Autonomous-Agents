"""Per-role model allocation, derived from the agent roster.

The roster is the single source of truth for which model each role uses. This
module turns that JSON into ordered ``(provider, model)`` pairs and validates
every entry against the allowlists that already gate spend:

* the provider must be one the role is approved to use (``role_routing``);
* a Cloudflare or NVIDIA model must appear in that provider's ``free_models``;
* a Gemini model must be one the router knows (the router then applies the
  project's ``GEMINI_FREE_MODELS`` allowlist and quota cooldowns).

Two roles therefore may pin two different Cloudflare models, which the single
``CLOUDFLARE_MODEL`` environment variable cannot express.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Mapping

from openfooty_agents.contracts.role_contract import Role
from openfooty_agents.providers.gemini_model_router import TASK_MODEL_ORDER
from openfooty_agents.providers.role_routing import providers_for_role

ROSTER_PATH = Path(__file__).resolve().parents[2] / "config" / "agent_roster.json"

# Providers whose allowed models are declared in the roster itself.
_ROSTER_ALLOWLISTED_PROVIDERS = frozenset({"cloudflare", "nvidia"})


class AllocationError(ValueError):
    """The roster allocates a role a provider or model it is not allowed to use."""


def _roster_payload(roster: Mapping | None = None) -> Mapping:
    if roster is not None:
        return roster
    return json.loads(ROSTER_PATH.read_text(encoding="utf-8"))


_ROUTABLE_STATUS = re.compile(r"^(candidate_for_[a-z_]+|verified_live_\d{4}_\d{2}_\d{2})$")


def _roster_allowlist(provider: str, roster: Mapping) -> frozenset[str]:
    """Return the models a roster provider declares as allocatable.

    Only two statuses are routable: a candidate awaiting its smoke test, and a
    model verified live on a stated date. A qualified status such as
    ``verified_live_patch_only`` or ``verified_live_slow`` records a measured
    limitation, and ``unavailable_*`` records a failed endpoint. Both stay in the
    roster for the next sweep and neither can be allocated, so an unknown status
    fails closed.
    """
    models = ((roster.get("providers") or {}).get(provider) or {}).get("free_models") or []
    return frozenset(
        entry["model_id"] for entry in models
        if isinstance(entry, dict) and entry.get("model_id")
        and _ROUTABLE_STATUS.match(str(entry.get("status", "")))
    )


@lru_cache(maxsize=1)
def _gemini_known_models() -> frozenset[str]:
    return frozenset(model for order in TASK_MODEL_ORDER.values() for model in order)


def _validate(role: Role, provider: str, model: str, roster: Mapping) -> None:
    if provider not in providers_for_role(role):
        raise AllocationError(f"{role.value} may not use provider {provider}")
    if provider in _ROSTER_ALLOWLISTED_PROVIDERS and model not in _roster_allowlist(provider, roster):
        raise AllocationError(f"{model} is not on the {provider} free-model allowlist")
    if provider == "gemini" and model not in _gemini_known_models():
        raise AllocationError(f"{model} is not a known Gemini text model")


def role_model_order(role: Role | str, *, roster: Mapping | None = None) -> tuple[tuple[str, str], ...]:
    """Return the role's primary and fallback models in preference order."""
    try:
        normalized = Role(role)
    except (TypeError, ValueError):
        raise AllocationError("Unknown agent role") from None
    payload = _roster_payload(roster)
    entry = next(
        (agent for agent in payload.get("agents", []) if agent.get("id") == normalized.value),
        None,
    )
    if entry is None:
        raise AllocationError(f"No roster entry for {normalized.value}")
    allocation = [entry.get("primary") or {}, *(entry.get("fallbacks") or [])]
    ordered: list[tuple[str, str]] = []
    for item in allocation:
        provider = str(item.get("provider") or "").strip().lower()
        model = str(item.get("model_id") or "").strip()
        if not provider or not model:
            raise AllocationError(f"{normalized.value} has an incomplete model allocation")
        _validate(normalized, provider, model, payload)
        if (provider, model) not in ordered:
            ordered.append((provider, model))
    return tuple(ordered)


def role_model_overrides(role: Role | str, *, roster: Mapping | None = None) -> dict[str, str]:
    """Return the first allocated model per provider, for adapter overrides."""
    overrides: dict[str, str] = {}
    for provider, model in role_model_order(role, roster=roster):
        overrides.setdefault(provider, model)
    return overrides


def allocation_problems(roster: Mapping | None = None) -> list[str]:
    """Return every role whose allocation violates an allowlist or provider rule."""
    payload = _roster_payload(roster)
    problems: list[str] = []
    for agent in payload.get("agents", []):
        role = agent.get("id")
        try:
            role_model_order(role, roster=payload)
        except AllocationError as exc:
            problems.append(f"{role}: {exc}")
    return problems
