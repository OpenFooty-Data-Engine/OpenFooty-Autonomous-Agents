"""Bounded, read-only completion investigation worker.

The worker reads a field-level queue, asks a grounded model for one evidence
envelope per item, re-validates the envelope locally, and writes candidates plus
a run report as artifacts. It performs no git operation and holds no publisher
credential; the deterministic engine workflow owns any data write.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from openfooty_agents.execution.evidence_extraction import (
    DETERMINISTIC_MODEL_ID,
    _RESULT_STATUS_ALIASES,
    extract_supplied_value,
    normalize_round_value,
    round_quote_supports,
)
from openfooty_agents.providers.http_adapters import ProviderError
from openfooty_agents.providers.investigation_budget import (
    BudgetExhausted,
    InvestigationBudget,
    estimate_tokens,
)
from openfooty_agents.providers.routing import FailureKind

WORKER_VERSION = "completion-worker-v1"
DEFERRED_PROVIDER_COOLDOWN = "DEFERRED_PROVIDER_COOLDOWN"
_PROVIDER_STOP_KINDS = frozenset({
    FailureKind.COOLDOWN.value,
    FailureKind.QUOTA_EXHAUSTED.value,
    FailureKind.PERMISSION.value,
    FailureKind.CONFIGURATION.value,
})

_OFFSET = re.compile(
    r"(?:UTC|GMT)\s*[+-]\s*\d{1,2}(?::?\d{2})?|[+-]\d{1,2}:?\d{2}\b|(?<=\d)Z\b",
    re.IGNORECASE,
)
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LABEL_KICKOFF = re.compile(
    r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+)?"
    r"(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+"
    r"(\d{4}),?\s+(\d{2}:\d{2})\s*(GMT|UTC|BST|CET|CEST|WET|WEST|EET|EEST)\b",
    re.IGNORECASE,
)
_ZONE_HOURS = {
    "GMT": 0, "UTC": 0, "BST": 1, "CET": 1, "CEST": 2,
    "WET": 0, "WEST": 1, "EET": 2, "EEST": 3,
}
_CLOCK_TIME = re.compile(r"\b\d{1,2}:\d{2}\b")
_KICKOFF_TIME_FIELDS = frozenset({"kickoff_time_local", "kickoff_utc"})
_STATUS_EVIDENCE = re.compile(
    r"\b(?:scheduled|not started|ns|live|in play|1h|2h|ht|completed|final|ft|"
    r"full[- ]time|finished|postponed|postp|cancelled|canceled|abandoned|"
    r"suspended|awarded|walkover|unknown)\b",
    re.IGNORECASE,
)
_ASCII_INTEGER = re.compile(r"^[0-9]+$")
_ASCII_SIGNED_INTEGER = re.compile(r"^-?[0-9]+$")
_RESULT_STATUSES = frozenset({
    "completed", "final", "postponed", "cancelled", "abandoned",
    "scheduled", "live", "unknown",
})
_FIXTURE_STATUSES = frozenset({
    "scheduled", "live", "completed", "postponed", "cancelled", "abandoned", "unknown",
})
_SCORE_FIELDS = frozenset({
    "home_score", "away_score", "half_time_home_score", "half_time_away_score",
})
_TYPED_DATASET_FIELDS = {
    "teams": frozenset({"canonical_name", "country", "competition_id"}),
    "team_aliases": frozenset({"team_id", "source_team_id", "alias"}),
    "standings": frozenset({
        "position", "points", "played", "goal_difference", "goals_for",
        "goals_against", "standings_as_of",
    }),
    "match_statistics": frozenset({
        "shots", "shots_on_target", "possession", "passes", "pass_accuracy",
    }),
    "team_performance": frozenset({
        "matches", "wins", "draws", "losses", "goals_for", "goals_against",
        "points_per_game",
    }),
    "player_availability": frozenset({
        "player_id", "team_id", "status", "importance", "observed_at_utc",
    }),
    "tactical_observations": frozenset({
        "team_id", "formation", "pressing", "build_up", "observed_at_utc",
    }),
    "tactical_assessments": frozenset({
        "team_id", "formula_version", "rules_version", "score", "as_of_utc",
    }),
}
_TYPED_INTEGER_FIELDS = frozenset({
    "position", "points", "played", "goals_for", "goals_against",
    "shots", "shots_on_target", "passes", "matches", "wins", "draws", "losses",
})
_TYPED_SIGNED_INTEGER_FIELDS = frozenset({"goal_difference"})
_TYPED_PERCENT_FIELDS = frozenset({"possession", "pass_accuracy", "importance", "score"})
_AVAILABILITY_STATUSES = frozenset({
    "available", "out", "suspended", "doubtful", "probable",
    "bench_regular", "starter_on_bench", "in_xi", "unverified_rumour",
})

DEFAULT_ALLOWED_HOSTS = frozenset({
    "www.premierleague.com", "www.bundesliga.com", "www.laliga.com",
    "www.legaseriea.it", "www.ligue1.fr", "www.uefa.com", "www.dfb.de",
    "datencenter.dfb.de", "www.eredivisie.nl", "www.ligaportugal.pt",
    "www.espn.com", "www.openligadb.de", "api.openligadb.de",
    "footballapi.pulselive.com",
    "www.football-data.co.uk", "raw.githubusercontent.com", "github.com",
    "www.statsbomb.com", "www.arsenal.com", "www.chelseafc.com",
    "www.liverpoolfc.com", "www.mancity.com", "www.manutd.com",
    "www.tottenhamhotspur.com", "www.nottinghamforest.co.uk",
    "www.realmadrid.com", "www.fcbarcelona.com", "fcbayern.com",
    "www.juventus.com", "www.psg.fr", "www.thefa.com",
    "www.wikidata.org", "query.wikidata.org", "web.archive.org", "archive.org",
})
DEFAULT_HOST_PATH_PREFIXES = {
    "footballapi.pulselive.com": ("/football/",),
}
DEFAULT_AGGREGATOR_HOSTS = frozenset({
    "open-matchday", "strikerapi", "sportstatsapi", "sportsapipro",
    "flashscore", "sofascore", "livescore", "sporting-events.org",
    "fixturedownload.com",
})

Investigator = Callable[[str], Any]


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _host_matches(host: str, allowlist: Iterable[str]) -> bool:
    labels = host.split(".")
    return any(
        host == allowed or host.endswith("." + allowed) or allowed in labels
        for allowed in allowlist
    )


def is_allowlisted_host(url: str, allowed_hosts: Iterable[str] = DEFAULT_ALLOWED_HOSTS) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host or not _host_matches(host, allowed_hosts):
        return False
    prefixes = DEFAULT_HOST_PATH_PREFIXES.get(host)
    if prefixes is None:
        return True
    raw_path = parsed.path or "/"
    if ".." in raw_path.split("/"):
        return False
    path = posixpath.normpath(raw_path)
    return any(path.startswith(prefix) for prefix in prefixes)


def is_aggregator_host(url: str, aggregator_hosts: Iterable[str] = DEFAULT_AGGREGATOR_HOSTS) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return bool(host) and _host_matches(host, aggregator_hosts)


def build_investigation_prompt(
    item: Mapping[str, Any],
    *,
    require_supplied_evidence: bool = False,
) -> str:
    """Build one deterministic, read-only investigation prompt."""
    evidence = [
        row for row in (item.get("evidence") or [])
        if isinstance(row, Mapping)
    ]
    header = (
        "You are a football data-completion investigator. Interpret only the "
        "evidence supplied below. Do not search the web, do not invent a URL, "
        "and do not quote a page that is not supplied. Never infer a value from "
        "the date, the fixture's presence, or another field. For result_status, "
        "only propose a value when the selected quote contains a status word.\n\n"
    )
    body = (
        f"dataset: {item.get('dataset')}\n"
        f"entity_key: {item.get('entity_key')}\n"
        f"field_name: {item.get('field_name')}\n"
        f"current_state: {item.get('state')}\n"
        f"current_value: {item.get('current_value') or ''}\n"
        f"observed_values: {json.dumps(item.get('observed_values') or [], sort_keys=True)}\n"
    )
    if evidence:
        supplied = [
            {
                "evidence_id": row.get("evidence_id"),
                "source_id": row.get("source_id"),
                "url": row.get("url"),
                "retrieved_at_utc": row.get("retrieved_at_utc"),
                "quote": row.get("quote"),
            }
            for row in evidence
        ]
        return (
            header
            + body
            + "\nSupplied evidence:\n"
            + json.dumps(supplied, indent=2, sort_keys=True)
            + "\n\nReturn exactly one JSON object with these keys:\n"
            "- proposed_value: string copied or normalized from one supplied quote\n"
            "- evidence_id: the exact evidence_id that supports proposed_value\n"
            "- confidence: number between 0 and 1\n"
            "- adjudication: optional object with evidence_ids (at least two supplied "
            "IDs) and reason, required when observed_values disagree\n\n"
            "Do not return source_url or quoted_evidence. If no supplied evidence "
            "supports a value, return {\"proposed_value\": \"\", \"evidence_id\": \"\", "
            "\"confidence\": 0}. Do not explain outside JSON."
        )
    if require_supplied_evidence:
        return header + body + "\nNo verified evidence was supplied; abstain.\n"
    return (
        header
        + body
        + "\nNo supplied evidence is available. This legacy route may cite one "
        "HTTPS official source.\n\n"
        "Return exactly one JSON object with these keys:\n"
        "- proposed_value: string\n"
        "- source_url: HTTPS URL on an official league/club or approved public source\n"
        "- retrieved_at_utc: ISO-8601 timestamp with Z or an offset\n"
        "- quoted_evidence: the verbatim sentence/table row that supports proposed_value\n"
        "- confidence: number between 0 and 1\n"
        "- adjudication: optional object with sources (at least two HTTPS URLs) and reason\n\n"
        "If you cannot find a source, return {\"proposed_value\": \"\", "
        "\"source_url\": \"\", \"retrieved_at_utc\": \"\", \"quoted_evidence\": \"\", "
        "\"confidence\": 0}. Do not explain outside JSON."
    )


def parse_json_object(text: str) -> dict[str, Any]:
    """Parse a model response that must be one JSON object; tolerate a code fence."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("empty model response")
    candidate = text.strip()
    if candidate.startswith("```"):
        lines = candidate.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        candidate = "\n".join(lines).strip()
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("model response is not a JSON object") from None
        payload = json.loads(candidate[start:end + 1])
    if not isinstance(payload, dict):
        raise ValueError("model response is not a JSON object")
    return payload


def _utc(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("missing retrieved_at_utc")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("invalid retrieved_at_utc") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timezone-naive retrieved_at_utc")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _label_kickoff_utc(text: str) -> datetime | None:
    match = _LABEL_KICKOFF.search(text)
    if match is None:
        return None
    day, month, year, clock, zone = match.groups()
    try:
        parsed = datetime.strptime(f"{day} {month} {year} {clock}", "%d %b %Y %H:%M")
    except ValueError:
        return None
    offset = timezone(timedelta(hours=_ZONE_HOURS[zone.upper()]))
    return parsed.replace(tzinfo=offset).astimezone(timezone.utc)


def _quoted_kickoff_utc(quote: str) -> datetime | None:
    payload = None
    try:
        payload = json.loads(quote)
    except (TypeError, ValueError):
        pass
    if isinstance(payload, Mapping):
        for key in ("kickoff", "provisionalKickoff"):
            block = payload.get(key)
            if not isinstance(block, Mapping):
                continue
            millis = block.get("millis")
            if isinstance(millis, (int, float)) and not isinstance(millis, bool):
                if isinstance(millis, float) and not millis.is_integer():
                    return None
                seconds, remainder = divmod(int(millis), 1000)
                if remainder:
                    return None
                resolved = datetime.fromtimestamp(seconds, tz=timezone.utc)
                label = str(block.get("label") or "").strip()
                if label:
                    labelled = _label_kickoff_utc(label)
                    if labelled is None or labelled != resolved:
                        return None
                return resolved
        explicit = str(payload.get("matchDateTimeUTC") or "").strip()
        if explicit:
            try:
                normalized = _utc(explicit)
            except ValueError:
                return None
            return datetime.fromisoformat(
                normalized.replace("Z", "+00:00")
            ).astimezone(timezone.utc)
    return _label_kickoff_utc(quote)


def _quote_supports_value(field_name: str, value: str, quote: str) -> bool:
    if value.casefold() in quote.casefold():
        return True
    if field_name == "round":
        return round_quote_supports(value, quote)
    if field_name == "result_status":
        normalized = value.casefold()
        return any(
            target == normalized
            and re.search(rf"\b{re.escape(alias)}\b", quote, re.IGNORECASE)
            for alias, target in _RESULT_STATUS_ALIASES.items()
        )
    if field_name != "kickoff_utc":
        return False
    quoted = _quoted_kickoff_utc(quote)
    if quoted is None:
        return False
    try:
        proposed = datetime.fromisoformat(_utc(value).replace("Z", "+00:00"))
    except ValueError:
        return False
    return proposed == quoted


def _reject_record(
    item: Mapping[str, Any],
    reason: str,
    *,
    model_id: str,
    prompt_sha256: str,
    response_sha256: str,
) -> dict[str, Any]:
    return {
        "dataset": item.get("dataset"),
        "entity_key": item.get("entity_key"),
        "field_name": item.get("field_name"),
        "current_state": item.get("state"),
        "current_value": item.get("current_value") or "",
        "proposed_value": "",
        "source_url": "",
        "retrieved_at_utc": "",
        "quoted_evidence": "",
        "confidence": 0,
        "model_id": model_id,
        "prompt_sha256": prompt_sha256,
        "response_sha256": response_sha256,
        "validator_outcome": "REJECT",
        "validator_reason": reason,
    }


def _typed_reasons(
    dataset: str,
    field_name: str,
    value: str,
    envelope: Mapping[str, Any],
) -> list[str]:
    if field_name not in _TYPED_DATASET_FIELDS[dataset]:
        return ["UNSUPPORTED_TYPED_FIELD"]
    reasons: list[str] = []
    if field_name in _TYPED_SIGNED_INTEGER_FIELDS:
        if not _ASCII_SIGNED_INTEGER.fullmatch(value):
            reasons.append("TYPED_VALUE_MUST_BE_INTEGER")
    elif field_name in _TYPED_INTEGER_FIELDS:
        if not _ASCII_INTEGER.fullmatch(value):
            reasons.append("TYPED_VALUE_MUST_BE_NON_NEGATIVE_INTEGER")
        elif field_name == "position" and int(value) < 1:
            reasons.append("POSITION_MUST_BE_AT_LEAST_ONE")
    elif field_name in _TYPED_PERCENT_FIELDS:
        try:
            numeric = float(value)
        except ValueError:
            reasons.append("TYPED_VALUE_MUST_BE_NUMERIC")
        else:
            if not 0 <= numeric <= 100:
                reasons.append("PERCENT_OUT_OF_RANGE")
    elif field_name == "points_per_game":
        try:
            numeric = float(value)
        except ValueError:
            reasons.append("TYPED_VALUE_MUST_BE_NUMERIC")
        else:
            if numeric < 0:
                reasons.append("POINTS_PER_GAME_MUST_NOT_BE_NEGATIVE")
    elif field_name == "status" and dataset == "player_availability":
        if value.casefold() not in _AVAILABILITY_STATUSES:
            reasons.append("UNKNOWN_AVAILABILITY_STATUS")
    elif field_name in {"observed_at_utc", "standings_as_of", "as_of_utc"}:
        try:
            _utc(value)
        except ValueError:
            reasons.append("TYPED_TIMESTAMP_MUST_BE_TIMEZONE_AWARE")
    if dataset == "tactical_assessments":
        if not str(envelope.get("formula_version") or "").strip():
            reasons.append("FORMULA_VERSION_REQUIRED")
        if not str(envelope.get("rules_version") or "").strip():
            reasons.append("RULES_VERSION_REQUIRED")
    return reasons


def validate_candidate(
    item: Mapping[str, Any],
    envelope: Mapping[str, Any],
    *,
    model_id: str,
    prompt_sha256: str,
    response_sha256: str,
    allowed_hosts: Iterable[str] = DEFAULT_ALLOWED_HOSTS,
    aggregator_hosts: Iterable[str] = DEFAULT_AGGREGATOR_HOSTS,
    evidence: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Return an envelope with validator_outcome/validator_reason filled in."""
    base = {
        "dataset": item.get("dataset"),
        "entity_key": item.get("entity_key"),
        "field_name": item.get("field_name"),
        "current_state": item.get("state"),
        "current_value": item.get("current_value") or "",
        "model_id": model_id,
        "prompt_sha256": prompt_sha256,
        "response_sha256": response_sha256,
    }
    supplied = [row for row in evidence if isinstance(row, Mapping)]
    evidence_by_id = {
        str(row.get("evidence_id") or "").strip(): row
        for row in supplied
        if str(row.get("evidence_id") or "").strip()
    }

    def reject(reason: str) -> dict[str, Any]:
        return {
            **base,
            "proposed_value": str(envelope.get("proposed_value") or ""),
            "source_url": str(envelope.get("source_url") or ""),
            "retrieved_at_utc": str(envelope.get("retrieved_at_utc") or ""),
            "quoted_evidence": str(envelope.get("quoted_evidence") or ""),
            "confidence": envelope.get("confidence"),
            "validator_outcome": "REJECT",
            "validator_reason": reason,
        }

    hard = str(item.get("abstain_reason") or "").strip()
    if hard:
        return {
            **base, "proposed_value": "", "source_url": "", "retrieved_at_utc": "",
            "quoted_evidence": "", "confidence": 0, "abstain_reason": hard,
            "validator_outcome": "ABSTAIN", "validator_reason": hard,
        }

    if supplied:
        evidence_id = str(envelope.get("evidence_id") or "").strip()
        if not evidence_id:
            return reject("EVIDENCE_ID_REQUIRED")
        chosen = evidence_by_id.get(evidence_id)
        if chosen is None:
            return reject("EVIDENCE_ID_NOT_SUPPLIED")
        if str(chosen.get("evidence_id") or "").strip() != evidence_id:
            return reject("EVIDENCE_ID_MISMATCH")
        authority = chosen.get("authority")
        content_sha256 = str(chosen.get("content_sha256") or "").strip()
        if (
            isinstance(authority, bool)
            or not isinstance(authority, (int, float))
            or not 0 <= authority <= 1
            or len(content_sha256) != 64
            or any(char not in "0123456789abcdef" for char in content_sha256)
        ):
            return reject("EVIDENCE_METADATA_MISSING")
        if (
            str(item.get("field_name") or "") in {
                "kickoff_utc", "kickoff_time_local", "kickoff_timezone",
            }
            and not str(chosen.get("source_name") or "").strip()
        ):
            return reject("EVIDENCE_SOURCE_NAME_REQUIRED")
        supplied_url = str(chosen.get("url") or "").strip()
        supplied_quote = str(chosen.get("quote") or "").strip()
        supplied_retrieved = str(chosen.get("retrieved_at_utc") or "").strip()
        if envelope.get("source_url") and str(envelope.get("source_url")).strip() != supplied_url:
            return reject("MODEL_SUPPLIED_SOURCE_URL")
        if envelope.get("quoted_evidence") and str(envelope.get("quoted_evidence")).strip() != supplied_quote:
            return reject("MODEL_SUPPLIED_QUOTE")
        envelope = {
            **envelope,
            "source_url": supplied_url,
            "retrieved_at_utc": supplied_retrieved,
            "quoted_evidence": supplied_quote,
        }

    try:
        value = str(envelope.get("proposed_value") or "").strip()
        if str(item.get("field_name") or "") == "kickoff_time_local" and "T" in value:
            try:
                value = datetime.fromisoformat(value).strftime("%H:%M")
            except ValueError:
                pass
        if str(item.get("field_name") or "") == "round":
            value = normalize_round_value(value)
        source_url = str(envelope.get("source_url") or "").strip()
        quote = str(envelope.get("quoted_evidence") or "").strip()
        confidence = envelope.get("confidence")
        if not value:
            raise ValueError("MISSING_PROPOSED_VALUE")
        if not source_url:
            raise ValueError("MISSING_SOURCE_URL")
        parsed = urlparse(source_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("SOURCE_URL_MUST_BE_HTTPS")
        if is_aggregator_host(source_url, aggregator_hosts):
            raise ValueError("AGGREGATOR_MIRROR_IS_NOT_INDEPENDENT")
        if not is_allowlisted_host(source_url, allowed_hosts):
            raise ValueError("SOURCE_HOST_NOT_ALLOWLISTED")
        if not quote:
            raise ValueError("MISSING_QUOTED_EVIDENCE")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
            raise ValueError("INVALID_CONFIDENCE")
        retrieved = _utc(envelope.get("retrieved_at_utc"))
    except ValueError as exc:
        return {
            **base, "proposed_value": str(envelope.get("proposed_value") or ""),
            "source_url": str(envelope.get("source_url") or ""),
            "retrieved_at_utc": str(envelope.get("retrieved_at_utc") or ""),
            "quoted_evidence": str(envelope.get("quoted_evidence") or ""),
            "confidence": envelope.get("confidence"),
            "validator_outcome": "REJECT", "validator_reason": str(exc),
        }

    reasons: list[str] = []
    field_name = str(item.get("field_name") or "")
    dataset = str(item.get("dataset") or "")
    if dataset in _TYPED_DATASET_FIELDS:
        reasons.extend(_typed_reasons(dataset, field_name, value, envelope))
    elif field_name == "kickoff_timezone":
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            reasons.append("INVALID_IANA_TIMEZONE")
        if not _OFFSET.search(quote):
            reasons.append("TIMEZONE_SOURCE_HAS_NO_UTC_OFFSET")
    elif field_name in _SCORE_FIELDS:
        if not _ASCII_INTEGER.fullmatch(value) or int(value) > 99:
            reasons.append("SCORE_OUT_OF_RANGE")
    elif field_name == "result_status":
        if value.casefold() not in _RESULT_STATUSES:
            reasons.append("UNKNOWN_RESULT_STATUS")
    elif field_name == "status":
        if value.casefold() not in _FIXTURE_STATUSES:
            reasons.append("UNKNOWN_FIXTURE_STATUS")
    elif field_name == "venue" and len(value) > 200:
        reasons.append("VALUE_TOO_LONG")
    elif field_name == "round" and len(value) > 100:
        reasons.append("VALUE_TOO_LONG")
    elif field_name in {"kickoff_time_local", "kickoff_time_utc", "kickoff_utc"}:
        if _DATE_ONLY.fullmatch(value):
            reasons.append("KICKOFF_TIME_FROM_DATE_ONLY_SOURCE")

    if field_name != "kickoff_timezone" and not _quote_supports_value(field_name, value, quote):
        reasons.append("QUOTE_DOES_NOT_CONTAIN_VALUE")

    chosen = evidence_by_id.get(str(envelope.get("evidence_id") or "").strip(), {})
    if str(item.get("state") or "") == "CONFLICTING":
        current = str(item.get("current_value") or "").strip()
        if field_name == "round" and current:
            current = normalize_round_value(current)
        agrees_with_current = bool(current) and value.casefold() == current.casefold()
        if agrees_with_current:
            if supplied and not _quote_supports_value(
                field_name, value, str(chosen.get("quote") or ""),
            ):
                reasons.append("CONFLICT_AGREEMENT_EVIDENCE_DOES_NOT_SUPPORT_VALUE")
        else:
            adjudication = envelope.get("adjudication")
            if not isinstance(adjudication, Mapping):
                reasons.append("CONTRADICTION_REQUIRES_ADJUDICATION")
            else:
                reason = adjudication.get("reason")
                if supplied:
                    evidence_ids = adjudication.get("evidence_ids")
                    if not isinstance(evidence_ids, list) or len(evidence_ids) < 2:
                        reasons.append("ADJUDICATION_REQUIRES_TWO_EVIDENCE_IDS")
                    elif any(
                        not isinstance(value, str) or value not in evidence_by_id
                        for value in evidence_ids
                    ):
                        reasons.append("ADJUDICATION_EVIDENCE_ID_NOT_SUPPLIED")
                else:
                    sources = adjudication.get("sources")
                    if not isinstance(sources, list) or len(sources) < 2:
                        reasons.append("ADJUDICATION_REQUIRES_TWO_SOURCES")
                    elif any(not isinstance(url, str) or urlparse(url).scheme != "https" for url in sources):
                        reasons.append("ADJUDICATION_SOURCES_MUST_BE_HTTPS")
                    elif not any(is_allowlisted_host(url, allowed_hosts) for url in sources):
                        reasons.append("ADJUDICATION_REQUIRES_AN_OFFICIAL_SOURCE")
                if not isinstance(reason, str) or not reason.strip():
                    reasons.append("ADJUDICATION_REQUIRES_A_REASON")

    return {
        **base,
        "proposed_value": value,
        "source_url": source_url,
        "retrieved_at_utc": retrieved,
        "quoted_evidence": quote,
        "evidence_sha256": hashlib.sha256(quote.encode("utf-8")).hexdigest(),
        "evidence_id": str(envelope.get("evidence_id") or "").strip(),
        "evidence_source_id": str(chosen.get("source_id") or ""),
        "evidence_authority": chosen.get("authority"),
        "evidence_content_sha256": str(chosen.get("content_sha256") or ""),
        "timezone_source": (
            str(chosen.get("source_name") or chosen.get("source_id") or "")
            if str(item.get("field_name") or "") in {
                "kickoff_utc", "kickoff_time_local", "kickoff_timezone",
            }
            else ""
        ),
        "confidence": float(confidence),
        "adjudication": envelope.get("adjudication"),
        "validator_outcome": "REJECT" if reasons else "ACCEPT",
        "validator_reason": ";".join(dict.fromkeys(reasons)),
    }


def run_completion_worker(
    items: Iterable[Mapping[str, Any]],
    investigate: Investigator,
    *,
    budget: InvestigationBudget | None = None,
    model_id: str = "gemini-3.8-flash",
    allowed_hosts: Iterable[str] = DEFAULT_ALLOWED_HOSTS,
    aggregator_hosts: Iterable[str] = DEFAULT_AGGREGATOR_HOSTS,
    generated_at_utc: str | None = None,
    require_supplied_evidence: bool = False,
    stop_on_provider_cooldown: bool = True,
) -> dict[str, Any]:
    """Investigate queued items within a bounded budget and emit candidates."""
    active_budget = budget or InvestigationBudget()
    queue_items = [item for item in items if isinstance(item, Mapping)]
    candidates: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    def defer(entry: Mapping[str, Any]) -> dict[str, Any]:
        entry_evidence = [
            row for row in (entry.get("evidence") or []) if isinstance(row, Mapping)
        ]
        return validate_candidate(
            {**entry, "abstain_reason": DEFERRED_PROVIDER_COOLDOWN},
            {},
            model_id=model_id,
            prompt_sha256=_canonical_sha256(""),
            response_sha256=_canonical_sha256(""),
            allowed_hosts=allowed_hosts,
            aggregator_hosts=aggregator_hosts,
            evidence=entry_evidence,
        )

    for index, item in enumerate(queue_items):
        evidence = [
            row for row in (item.get("evidence") or [])
            if isinstance(row, Mapping)
        ]
        if str(item.get("abstain_reason") or "").strip():
            prompt = build_investigation_prompt(
                item, require_supplied_evidence=require_supplied_evidence
            )
            candidates.append(validate_candidate(
                item, {}, model_id=model_id,
                prompt_sha256=_canonical_sha256(prompt),
                response_sha256=_canonical_sha256(""),
                allowed_hosts=allowed_hosts, aggregator_hosts=aggregator_hosts,
                evidence=evidence,
            ))
            continue
        if require_supplied_evidence and not evidence:
            prompt = build_investigation_prompt(item, require_supplied_evidence=True)
            candidates.append(validate_candidate(
                {**item, "abstain_reason": "NO_SUPPLIED_EVIDENCE"},
                {}, model_id=model_id, prompt_sha256=_canonical_sha256(prompt),
                response_sha256=_canonical_sha256(""),
                allowed_hosts=allowed_hosts, aggregator_hosts=aggregator_hosts,
                evidence=evidence,
            ))
            continue
        if (
            str(item.get("field_name") or "") in _KICKOFF_TIME_FIELDS
            and evidence
            and not any(_CLOCK_TIME.search(str(row.get("quote") or "")) for row in evidence)
        ):
            prompt = build_investigation_prompt(
                item, require_supplied_evidence=require_supplied_evidence
            )
            candidates.append(validate_candidate(
                {**item, "abstain_reason": "NO_PUBLISHED_KICKOFF_TIME"},
                {}, model_id=model_id, prompt_sha256=_canonical_sha256(prompt),
                response_sha256=_canonical_sha256(""), allowed_hosts=allowed_hosts,
                aggregator_hosts=aggregator_hosts, evidence=evidence,
            ))
            continue
        if (
            str(item.get("field_name") or "") == "result_status"
            and evidence
            and not any(_STATUS_EVIDENCE.search(str(row.get("quote") or "")) for row in evidence)
        ):
            prompt = build_investigation_prompt(
                item, require_supplied_evidence=require_supplied_evidence
            )
            candidates.append(validate_candidate(
                {**item, "abstain_reason": "NO_STATUS_EVIDENCE"},
                {}, model_id=model_id, prompt_sha256=_canonical_sha256(prompt),
                response_sha256=_canonical_sha256(""), allowed_hosts=allowed_hosts,
                aggregator_hosts=aggregator_hosts, evidence=evidence,
            ))
            continue
        deterministic = extract_supplied_value(item)
        if deterministic is not None:
            prompt = build_investigation_prompt(
                item, require_supplied_evidence=require_supplied_evidence
            )
            candidates.append(validate_candidate(
                item, deterministic, model_id=DETERMINISTIC_MODEL_ID,
                prompt_sha256=_canonical_sha256(prompt),
                response_sha256=_canonical_sha256(json.dumps(deterministic, sort_keys=True)),
                allowed_hosts=allowed_hosts, aggregator_hosts=aggregator_hosts,
                evidence=evidence,
            ))
            continue
        prompt = build_investigation_prompt(
            item, require_supplied_evidence=require_supplied_evidence
        )
        try:
            active_budget.consume(estimate_tokens(prompt))
        except BudgetExhausted as exc:
            candidates.append(validate_candidate(
                {**item, "abstain_reason": f"ABSTAINED_{exc.reason.upper()}"},
                {}, model_id=model_id, prompt_sha256=_canonical_sha256(prompt),
                response_sha256=_canonical_sha256(""), allowed_hosts=allowed_hosts,
                aggregator_hosts=aggregator_hosts,
            ))
            continue

        response_text = ""
        response_model = model_id
        try:
            response = investigate(prompt)
            response_text = response.text if hasattr(response, "text") else str(response)
            response_model = str(getattr(response, "model", "") or model_id)
            envelope = parse_json_object(response_text)
        except ProviderError as exc:
            failure_kind = str(getattr(exc.kind, "value", exc.kind))
            errors.append({
                "entity_key": str(item.get("entity_key") or ""),
                "field_name": str(item.get("field_name") or ""),
                "error": f"provider_{failure_kind}",
            })
            if stop_on_provider_cooldown and failure_kind in _PROVIDER_STOP_KINDS:
                candidates.append(validate_candidate(
                    {**item, "abstain_reason": DEFERRED_PROVIDER_COOLDOWN},
                    {}, model_id=model_id, prompt_sha256=_canonical_sha256(prompt),
                    response_sha256=_canonical_sha256(response_text), allowed_hosts=allowed_hosts,
                    aggregator_hosts=aggregator_hosts, evidence=evidence,
                ))
                candidates.extend(defer(remaining) for remaining in queue_items[index + 1:])
                break
            candidates.append(validate_candidate(
                {**item, "abstain_reason": "ABSTAINED_NO_MODEL"},
                {}, model_id=model_id, prompt_sha256=_canonical_sha256(prompt),
                response_sha256=_canonical_sha256(response_text), allowed_hosts=allowed_hosts,
                aggregator_hosts=aggregator_hosts, evidence=evidence,
            ))
            continue
        except (ValueError, json.JSONDecodeError):
            errors.append({
                "entity_key": str(item.get("entity_key") or ""),
                "field_name": str(item.get("field_name") or ""),
                "error": "MALFORMED_JSON",
            })
            candidates.append(_reject_record(
                item, "MALFORMED_JSON", model_id=model_id,
                prompt_sha256=_canonical_sha256(prompt),
                response_sha256=_canonical_sha256(response_text),
            ))
            continue
        except Exception as exc:
            errors.append({
                "entity_key": str(item.get("entity_key") or ""),
                "field_name": str(item.get("field_name") or ""),
                "error": type(exc).__name__,
            })
            candidates.append(validate_candidate(
                {**item, "abstain_reason": "ABSTAINED_INVESTIGATION_ERROR"},
                {}, model_id=model_id, prompt_sha256=_canonical_sha256(prompt),
                response_sha256=_canonical_sha256(response_text), allowed_hosts=allowed_hosts,
                aggregator_hosts=aggregator_hosts, evidence=evidence,
            ))
            continue

        candidates.append(validate_candidate(
            item, envelope, model_id=response_model,
            prompt_sha256=_canonical_sha256(prompt),
            response_sha256=_canonical_sha256(response_text),
            allowed_hosts=allowed_hosts, aggregator_hosts=aggregator_hosts,
            evidence=evidence,
        ))

    counts = {"ACCEPT": 0, "REJECT": 0, "ABSTAIN": 0}
    for candidate in candidates:
        counts[candidate["validator_outcome"]] += 1
    return {
        "worker_version": WORKER_VERSION,
        "generated_at_utc": (generated_at_utc or datetime.now(timezone.utc).isoformat()).replace("+00:00", "Z"),
        "budget": active_budget.snapshot(),
        "summary": {
            "queue_items": len(queue_items),
            "processed": len(candidates),
            "accepted": counts["ACCEPT"],
            "rejected": counts["REJECT"],
            "abstained": counts["ABSTAIN"],
            "errors": len(errors),
            "evidence_required": require_supplied_evidence,
            "items_with_supplied_evidence": sum(
                1 for item in queue_items if item.get("evidence")
            ),
            "items_without_supplied_evidence": sum(
                1 for item in queue_items if not item.get("evidence")
            ),
            "abstain_reasons": dict(sorted(Counter(
                str(candidate.get("validator_reason") or "")
                for candidate in candidates
                if candidate.get("validator_outcome") == "ABSTAIN"
            ).items())),
        },
        "candidates": candidates,
        "errors": errors,
    }


def write_worker_artifacts(result: Mapping[str, Any], output_dir: str | Path) -> tuple[Path, Path]:
    """Write completion_candidates.json and completion_worker_report.json."""
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    candidates_path = directory / "completion_candidates.json"
    report_path = directory / "completion_worker_report.json"
    candidates_payload = {
        "worker_version": result.get("worker_version"),
        "candidates": list(result.get("candidates") or []),
    }
    candidates_path.write_text(
        json.dumps(candidates_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    report = {key: value for key, value in result.items() if key != "candidates"}
    report_path.write_text(
        json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return candidates_path, report_path
