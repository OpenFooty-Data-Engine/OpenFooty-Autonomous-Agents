"""Deterministic extraction from supplied provider evidence.

A provider JSON quote often states the value directly. Reading that value
without a model is cheaper and more reliable than asking an LLM to copy it.
The completion validator and promotion gates still run unchanged, so this
module cannot bypass evidence, provenance or chronology checks.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping

DETERMINISTIC_MODEL_ID = "deterministic-evidence-v1"

_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "kickoff_time_local": (
        "kickoff_time_local", "matchDateTime", "kickoffTime", "kickoff_time", "time",
    ),
    "kickoff_timezone": ("kickoff_timezone", "timeZoneID", "timezone", "time_zone"),
    "venue": ("venue", "stadium", "locationStadium", "locationCity"),
    "round": ("round", "matchday", "groupName", "group"),
    "home_score": ("home_score", "homeScore", "home_goals", "homeGoals", "homeTeamScore"),
    "away_score": ("away_score", "awayScore", "away_goals", "awayGoals", "awayTeamScore"),
    "half_time_home_score": (
        "half_time_home_score", "halfTimeHomeScore", "htHomeScore", "home_score_ht",
    ),
    "half_time_away_score": (
        "half_time_away_score", "halfTimeAwayScore", "htAwayScore", "away_score_ht",
    ),
    "result_status": (
        "result_status", "resultStatus", "matchStatus", "match_status", "status",
        "lifecycle", "status_raw",
    ),
}

_RESULT_STATUS_VALUES = frozenset({
    "completed", "final", "postponed", "cancelled", "abandoned",
    "scheduled", "live", "unknown",
})
_SCORE_FIELDS = frozenset({
    "home_score", "away_score", "half_time_home_score", "half_time_away_score",
})

_RESULT_STATUS_ALIASES = {
    "ft": "final",
    "full time": "final",
    "full-time": "final",
    "finished": "final",
    "not started": "scheduled",
    "ns": "scheduled",
    "in play": "live",
    "1h": "live",
    "2h": "live",
    "ht": "live",
    "postp": "postponed",
    "canc": "cancelled",
    "canceled": "cancelled",
    "abd": "abandoned",
}


def _time_part(value: str) -> str:
    # A date without a clock time cannot satisfy kickoff_time_local. Return
    # empty so the worker falls back instead of proposing a misleading value.
    text = value.strip()
    if "T" in text:
        text = text.split("T", 1)[1]
    if len(text) >= 5 and text[2] == ":":
        return text[:5]
    return ""


_ROUND_PATTERNS = (
    re.compile(r"(?:matchday|gameweek|round|spieltag)\s*#?\s*(\d+)", re.IGNORECASE),
    re.compile(r"(\d+)\.\s*(?:spieltag|matchday|round)", re.IGNORECASE),
)


def normalize_round_value(value: str) -> str:
    text = value.strip()
    for pattern in _ROUND_PATTERNS:
        match = pattern.fullmatch(text)
        if match:
            return f"Matchday {int(match.group(1))}"
    if text.isdigit():
        return f"Matchday {int(text)}"
    return text


_TOP_LEVEL_ALIASES: dict[str, tuple[str, ...]] = {
    "kickoff_time_local": (
        "kickoff_time_local", "matchDateTime", "kickoffTime", "kickoff_time", "time",
    ),
    "kickoff_timezone": ("kickoff_timezone", "timeZoneID", "timezone", "time_zone"),
}

_NESTED_ALIASES: dict[str, tuple[str, tuple[str, ...]]] = {
    "venue": ("location", ("locationStadium", "locationCity", "venue", "stadium")),
    "round": ("group", ("groupName", "round", "matchday")),
    "home_score": ("score", ("home", "homeTeam", "home_score", "homeGoals")),
    "away_score": ("score", ("away", "awayTeam", "away_score", "awayGoals")),
    "half_time_home_score": (
        "halfTimeScore", ("home", "homeTeam", "home_score", "homeGoals"),
    ),
    "half_time_away_score": (
        "halfTimeScore", ("away", "awayTeam", "away_score", "awayGoals"),
    ),
}


def _string(value: Any) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return value.strip() if isinstance(value, str) else ""


_SCORE_INDEX = {
    "home_score": 0,
    "away_score": 1,
    "half_time_home_score": 0,
    "half_time_away_score": 1,
}


def _sequence_value(sequence: Any, index: int) -> str:
    if isinstance(sequence, (list, tuple)) and len(sequence) > index:
        return _string(sequence[index])
    return ""


def _score_sequence_value(field_name: str, payload: Mapping[str, Any]) -> tuple[str, str]:
    index = _SCORE_INDEX[field_name]
    score = payload.get("score")
    if field_name.startswith("half_time"):
        if isinstance(score, Mapping):
            for key in ("ht", "halfTime", "half_time"):
                value = _sequence_value(score.get(key), index)
                if value:
                    return f"score.{key}", value
        for key in ("halfTimeScore", "half_time_score"):
            container = payload.get(key)
            if isinstance(container, Mapping):
                aliases = (
                    ("home", "homeTeam", "home_score", "homeGoals")
                    if index == 0
                    else ("away", "awayTeam", "away_score", "awayGoals")
                )
                for alias in aliases:
                    value = _string(container.get(alias))
                    if value:
                        return f"{key}.{alias}", value
            value = _sequence_value(container, index)
            if value:
                return key, value
        return "", ""
    value = _sequence_value(score, index)
    if value:
        return "score", value
    if isinstance(score, Mapping):
        for key in ("ft", "fullTime", "full_time"):
            value = _sequence_value(score.get(key), index)
            if value:
                return f"score.{key}", value
    return "", ""


def _value_for(field_name: str, payload: Mapping[str, Any]) -> tuple[str, str]:
    if field_name in _SCORE_FIELDS:
        alias, value = _score_sequence_value(field_name, payload)
        if value:
            return alias, value
    if field_name == "round":
        gameweek = payload.get("gameweek")
        if isinstance(gameweek, Mapping):
            for alias in ("gameweek", "week", "number", "matchday"):
                value = _string(gameweek.get(alias))
                if value:
                    return f"gameweek.{alias}", value
        value = _string(gameweek)
        if value:
            return "gameweek", value
    container_key, nested_aliases = _NESTED_ALIASES.get(field_name, ("", ()))
    container = payload.get(container_key) if container_key else None
    if isinstance(container, Mapping):
        for alias in nested_aliases:
            value = _string(container.get(alias))
            if value:
                return alias, value
    for alias in _FIELD_ALIASES[field_name]:
        value = _string(payload.get(alias))
        if value:
            if field_name == "kickoff_time_local":
                value = _time_part(value)
            return alias, value
    return "", ""


def round_quote_supports(value: str, quote: str) -> bool:
    # The raw quote states the round as a provider label or number. The
    # canonical text differs only because the label was normalized.
    try:
        payload = json.loads(quote)
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(payload, Mapping):
        return False
    alias, raw = _value_for("round", payload)
    return bool(alias) and normalize_round_value(raw).casefold() == normalize_round_value(value).casefold()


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
        if not (alias and value):
            continue
        if field_name in _SCORE_FIELDS and not value.isdigit():
            continue
        if field_name == "result_status":
            normalized = _RESULT_STATUS_ALIASES.get(value.casefold(), value.casefold())
            if normalized not in _RESULT_STATUS_VALUES:
                continue
            if value.casefold() not in quote.casefold():
                continue
            value = normalized
        elif field_name == "round":
            value = normalize_round_value(value)
            if not value:
                continue
        elif value.casefold() not in quote.casefold():
            continue
        matches.append((evidence_id, value))
    if not matches:
        return None
    agreeing: dict[str, set[str]] = {}
    for evidence_id, value in matches:
        agreeing.setdefault(value, set()).add(evidence_id)
    value = sorted(agreeing, key=lambda candidate: (-len(agreeing[candidate]), candidate))[0]
    evidence_id = sorted(agreeing[value])[0]
    envelope: dict[str, Any] = {
        "proposed_value": value,
        "evidence_id": evidence_id,
        "confidence": 0.99,
    }
    if str(item.get("state") or "") == "CONFLICTING":
        current = str(item.get("current_value") or "").strip()
        if field_name == "round" and current:
            current = normalize_round_value(current)
        if value.casefold() != current.casefold() and len(agreeing[value]) < 2:
            return None
        if len(agreeing[value]) >= 2:
            envelope["adjudication"] = {
                "evidence_ids": sorted(agreeing[value]),
                "reason": "Two supplied provider quotes state the same value.",
            }
    return envelope
