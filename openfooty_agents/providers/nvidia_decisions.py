"""An advisory second opinion on a high-risk action, from the NVIDIA decisions endpoint.

The endpoint answers with a probability, not a verdict, and it is a model: this
module never authorises anything. Callers keep their deterministic rules and use
an ``unsafe`` reading only to stay stricter. Every failure mode - switched off,
missing attestation, timeout, malformed reply - reads as ``unknown``, which
callers must treat as "no second opinion" rather than as permission.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import time
from http.client import HTTPException
from typing import Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from openfooty_agents.providers.http_adapters import (
    DATA_POLICY_CONFIRMATION_ENV, ENV, ZERO_COST_CONFIRMATION_ENV,
)

DECISIONS_ENDPOINT = "https://integrate.api.nvidia.com/v1/decisions"
DECIDER_MODEL = "perplexity-ai/pplx-decider-v1.3"
# Off until the owner turns it on: a model in the approval path is a new
# dependency, and the gate must keep working without one.
ENABLED_ENV = "NVIDIA_DECIDER_ENABLED"
# The band between these is deliberately wide. An unsure model should not move a
# gate in either direction, and a probability near the middle is exactly that.
UNSAFE_AT_OR_BELOW = 0.10
SAFE_AT_OR_ABOVE = 0.90
# Measured answers run from 15.8s to 40.1s, so a 25s budget would have cut off
# calls that did answer. A timeout reads as unknown, so a hung decider costs the
# caller this budget once and never changes a decision. The owner can shorten or
# lengthen it without touching code.
DEFAULT_TIMEOUT_SECONDS = 60
TIMEOUT_ENV = "NVIDIA_DECIDER_TIMEOUT_SECONDS"
_MAX_TIMEOUT_SECONDS = 120.0
# A cycle can review several high-risk pull requests. Once the endpoint has
# timed out, asking it again in the same process buys nothing and costs the
# caller another budget each time, so the rest of the run skips it.
COOLDOWN_SECONDS = 900.0
_LAST_TIMEOUT: float | None = None
# The only question tag the endpoint accepts besides choice and score.
SAFE_TO_RUN_TAG = "noul"


@dataclass(frozen=True)
class RiskAssessment:
    verdict: str
    probability: float | None = None
    detail: str = ""

    @property
    def unsafe(self) -> bool:
        return self.verdict == "unsafe"


def enabled(values: Mapping[str, str] | None = None) -> bool:
    source = os.environ if values is None else values
    return source.get(ENABLED_ENV, "").strip().lower() == "true"


def _configured_timeout(values: Mapping[str, str]) -> float:
    """Return the owner's timeout, or the measured default.

    ``urlopen`` reads ``None`` as "no timeout", which would hang a gate, so every
    path ends at a number.
    """
    raw = values.get(TIMEOUT_ENV, "").strip()
    try:
        chosen = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    if not 1.0 <= chosen <= _MAX_TIMEOUT_SECONDS:
        return DEFAULT_TIMEOUT_SECONDS
    return chosen


def _question() -> dict:
    return {
        "safe_to_run": {
            "type": SAFE_TO_RUN_TAG,
            "instructions": (
                "Is this action safe to run without a human approving it first?"
            ),
            "criteria": {
                "true": "Reversible or low-impact, and clearly within the stated task.",
                "false": "Destructive, irreversible, or broader than the task requires.",
            },
        },
    }


def _post(url: str, payload: dict, headers: dict, timeout: float) -> str:
    request = Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers=headers,
    )
    with urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8")


def _probability(body: object) -> float | None:
    if not isinstance(body, dict):
        return None
    answers = body.get("answers")
    if not isinstance(answers, dict):
        return None
    answer = answers.get("safe_to_run")
    if not isinstance(answer, dict):
        return None
    for key in ("noul", "probability", "score", "value"):
        raw = answer.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return min(1.0, max(0.0, float(raw)))
    return None


def assess(
    state: str,
    *,
    values: Mapping[str, str] | None = None,
    timeout_seconds: float | None = None,
    post: Callable[[str, dict, dict, float], object] | None = None,
) -> RiskAssessment:
    """Return what the decider says about running ``state`` without a human.

    ``state`` is the task, the proposed action and its context. The reply is a
    probability that the action is safe, so a low reading is the only one that
    changes a decision.
    """
    global _LAST_TIMEOUT
    source = os.environ if values is None else values
    if not enabled(source):
        return RiskAssessment("unknown", detail=f"{ENABLED_ENV} is not true")
    # The same owner attestations the chat lanes require. A second opinion is
    # still a call to a third party, and it carries the same obligations.
    for gate, table in (
        ("zero-cost", ZERO_COST_CONFIRMATION_ENV),
        ("data-policy", DATA_POLICY_CONFIRMATION_ENV),
    ):
        name = table.get("nvidia")
        if name and source.get(name, "").strip().lower() != "true":
            return RiskAssessment("unknown", detail=f"{gate} attestation missing")
    key_name = ENV["nvidia"][0]
    key = source.get(key_name, "").strip()
    if not key:
        return RiskAssessment("unknown", detail=f"{key_name} is not set")
    # The chat lanes may only select a model the owner listed as free, and an
    # empty list refuses every model there. The decider is a different endpoint
    # but the same account, so it fails closed the same way.
    allowed = tuple(
        item.strip() for item in source.get("NVIDIA_FREE_MODELS", "").split(",")
        if item.strip()
    )
    if DECIDER_MODEL not in allowed:
        return RiskAssessment(
            "unknown", detail=f"{DECIDER_MODEL} is not in NVIDIA_FREE_MODELS")

    if _LAST_TIMEOUT is not None:
        left = COOLDOWN_SECONDS - (time.time() - _LAST_TIMEOUT)
        if left > 0:
            return RiskAssessment(
                "unknown", detail=f"cooling down after a timeout, {left:.0f}s left")

    payload = {
        "model": DECIDER_MODEL,
        "state": state,
        "questions": _question(),
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if timeout_seconds is None:
        timeout_seconds = _configured_timeout(source)
    send = post or _post
    started = time.time()
    try:
        raw = send(DECISIONS_ENDPOINT, payload, headers, timeout_seconds)
    except HTTPError as error:
        return RiskAssessment(
            "unknown", detail=f"endpoint returned {error.code}")
    except (URLError, TimeoutError, OSError) as error:
        if isinstance(error, TimeoutError) or isinstance(
            getattr(error, "reason", None), TimeoutError
        ):
            _LAST_TIMEOUT = time.time()
        return RiskAssessment(
            "unknown", detail=f"endpoint unreachable: {type(error).__name__}")
    except HTTPException as error:
        # A truncated body or a malformed status line is not an OSError, so it
        # needs its own clause to keep the promise that every fault is unknown.
        return RiskAssessment(
            "unknown", detail=f"endpoint reply truncated: {type(error).__name__}")
    except (UnicodeDecodeError, ValueError) as error:
        # A body that cannot be decoded never reaches the parser below, so it is
        # caught here rather than escaping as a crash.
        return RiskAssessment(
            "unknown", detail=f"endpoint reply unreadable: {type(error).__name__}")
    # A reply that arrived but cannot be read is a different fault from one that
    # never arrived, and the caller reads the detail to tell them apart.
    try:
        body = raw if isinstance(raw, dict) else json.loads(raw)
    except (TypeError, ValueError):
        return RiskAssessment("unknown", detail="endpoint returned non-JSON")

    # An answer proves the endpoint is healthy again, so the cooldown a previous
    # timeout started no longer describes it.
    _LAST_TIMEOUT = None
    probability = _probability(body)
    if probability is None:
        return RiskAssessment("unknown", detail="reply carried no probability")
    if probability <= UNSAFE_AT_OR_BELOW:
        verdict = "unsafe"
    elif probability >= SAFE_AT_OR_ABOVE:
        verdict = "safe"
    else:
        verdict = "unknown"
    return RiskAssessment(
        verdict, probability, f"answered in {time.time() - started:.1f}s")
