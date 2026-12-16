"""Deterministic extraction from supplied provider evidence.

A provider JSON quote often states the value directly. Reading that value
without a model is cheaper and more reliable than asking an LLM to copy it.
The completion validator and promotion gates still run unchanged, so this
module cannot bypass evidence, provenance or chronology checks.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

DETERMINISTIC_MODEL_ID = "deterministic-evidence-v1"

_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "kickoff_time_local": (
        "kickoff_time_local", "matchDateTime", "kickoffTime", "kickoff_time", "time",
    ),
    "kickoff_timezone": ("kickoff_timezone", "timeZoneID", "timezone", "time_zone"),
    "venue": (
        "venue", "stadium", "locationStadium", "locationCity", "location",
    ),
    "round": ("round", "matchday", "groupName", "group"),
}


def _time_part(value: str) -> str:
    text = value.strip()
    if "T" in text:
        text = text.split("T", 1)[1]
    if len(text) >= 5 and text[2] == ":":
        return text[:5]
    return ""


def _walk(value: Any, aliases: tuple[str, ...]) -> tuple[str, str]:
    if isinstance(value, Mapping):
        for alias in aliases:
            candidate = value.get(alias)
            if isinstance(candidate, str) and candidate.strip():
                return alias, candidate.strip()
        for nested in value.values():
            found = _walk(nested, aliases)
            if found[0]:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = _walk(nested, aliases)
            if found[0]:
                return found
    return "", ""


def _value_for(field_name: str, payload: Mapping[str, Any]) -> tuple[str, str]:
    alias, raw = _walk(payload, _FIELD_ALIASES[field_name])
    if not alias or not raw:
        return "", ""
    if field_name == "kickoff_time_local":
        return alias, _time_part(raw)
    return alias, raw


def extract_supplied_value(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a candidate envelope when a supplied quote states the value.

    Returns ``None`` when the field is unsupported, no quote is a JSON object,
    the value is absent, or a conflicting item lacks two agreeing quotes.
    """
    field_name = str(item.get("field_name") or "").strip()
    aliases = _FIELD_ALIASES.get(field_name)
    if aliases is None:
        return None
    rows = [
        row for row in (item.get("evidence") or [])
        if isinstance(row, Mapping)
    ]
    matches: list[tuple[str, str]] = []
    for row in rows:
        quote = str(row.get("quote") or "").strip()
        evidence_id = str(row.get("evidence_id") or "").strip()
        if not quote or not evidence_id:
            continue
        try:
            payload = json.loads(quote)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(payload, Mapping):
            continue
        alias, value = _value_for(field_name, payload)
        if alias and value and value.casefold() in quote.casefold():
            matches.append((evidence_id, value))
    if not matches:
        return None
    matches.sort(key=lambda row: row[0])
    evidence_id, value = matches[0]
    envelope: dict[str, Any] = {
        "proposed_value": value,
        "evidence_id": evidence_id,
        "confidence": 0.99,
    }
    if str(item.get("state") or "") == "CONFLICTING":
        agreeing = sorted({row[0] for row in matches if row[1] == value})
        if len(agreeing) < 2:
            return None
        envelope["adjudication"] = {
            "evidence_ids": agreeing,
            "reason": "Two supplied provider quotes state the same value.",
        }
    return envelope
