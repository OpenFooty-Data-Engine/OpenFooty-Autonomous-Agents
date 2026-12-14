"""Scheduler-ready completion execution with an explicit activation gate.

Both operator and scheduled triggers call the same bounded worker. The scheduled
trigger reads the hash-pinned release decision record and returns NOT_ACTIVATED
unless the owner-approved G1-C threshold record exists. No environment variable
or workflow flag can open the gate.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from openfooty_agents.execution.completion_kpi import CompletionKPIError, evaluate_activation
from openfooty_agents.execution.completion_worker import run_completion_worker
from openfooty_agents.providers.investigation_budget import InvestigationBudget

DEFAULT_POLICY_PATH = Path(
    os.environ.get("OPENFOOTY_RELEASE_DECISIONS", "engine/config/release_decisions.v1.json")
)
DEFAULT_PIN_PATH = Path(
    os.environ.get("OPENFOOTY_RELEASE_DECISIONS_PIN", "engine/config/release_decisions.v1.pin.json")
)


class CompletionPolicyError(ValueError):
    """The release decision record cannot be trusted."""


def _canonical_sha256(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _read_json(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise CompletionPolicyError(f"{label} is missing: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CompletionPolicyError(f"{label} is not valid JSON: {path}") from error
    if not isinstance(payload, dict):
        raise CompletionPolicyError(f"{label} must be a JSON object: {path}")
    return payload


def load_release_decisions(
    path: str | Path | None = None,
    *,
    pin_path: str | Path | None = None,
) -> dict[str, Any]:
    policy_path = Path(path) if path is not None else DEFAULT_POLICY_PATH
    pin = _read_json(Path(pin_path) if pin_path is not None else DEFAULT_PIN_PATH, "release decision pin")
    policy = _read_json(policy_path, "release decision record")
    body = {key: value for key, value in policy.items() if key != "policy_sha256"}
    if pin.get("sha256") != _canonical_sha256(body):
        raise CompletionPolicyError("release decision record does not match its pin")
    return policy


def scheduled_state(policy: Mapping[str, Any]) -> dict[str, Any]:
    """Return whether scheduled Live completion is activated, with a named reason."""
    live = policy.get("gemini_live")
    if not isinstance(live, Mapping):
        return {"enabled": False, "reason": "gemini_live_policy_missing"}
    if live.get("scheduled_live_enabled") is not True:
        return {"enabled": False, "reason": "scheduled_live_disabled"}
    if live.get("g1c_status") != "APPROVED":
        return {"enabled": False, "reason": "g1c_not_approved"}
    activation = live.get("activation")
    if not isinstance(activation, Mapping):
        return {"enabled": False, "reason": "activation_record_missing"}
    if not isinstance(activation.get("approved_threshold_record"), Mapping):
        return {"enabled": False, "reason": "approved_threshold_record_missing"}
    report = activation.get("kpi_report")
    if not isinstance(report, Mapping):
        return {"enabled": False, "reason": "kpi_report_missing"}
    try:
        decision = evaluate_activation(report, policy)
    except (CompletionKPIError, KeyError, TypeError, ValueError, OverflowError):
        return {"enabled": False, "reason": "activation_evidence_malformed"}
    if not decision.get("activated"):
        reasons = decision.get("reasons") or ["activation_evidence_invalid"]
        reason = "KPI_REPORT_MISMATCH" if "KPI_REPORT_MISMATCH" in reasons else reasons[0]
        return {"enabled": False, "reason": reason, "reasons": reasons}
    return {"enabled": True, "reason": "approved", "decision": decision}


def run_completion(
    items: Iterable[Mapping[str, Any]],
    investigate: Callable[[str], Any],
    *,
    budget: InvestigationBudget | None = None,
    model_id: str = "gemini-3.8-flash",
    allowed_hosts: Iterable[str] | None = None,
    aggregator_hosts: Iterable[str] | None = None,
    worker: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the one bounded worker used by every trigger."""
    kwargs: dict[str, Any] = {"budget": budget or InvestigationBudget(), "model_id": model_id}
    if allowed_hosts is not None:
        kwargs["allowed_hosts"] = allowed_hosts
    if aggregator_hosts is not None:
        kwargs["aggregator_hosts"] = aggregator_hosts
    return (worker or run_completion_worker)(list(items), investigate, **kwargs)


def run_operator_completion(
    items: Iterable[Mapping[str, Any]],
    investigate: Callable[[str], Any],
    **kwargs: Any,
) -> dict[str, Any]:
    result = run_completion(items, investigate, **kwargs)
    return {**result, "trigger": "operator", "status": "OPERATOR_RUN"}


def run_scheduled_completion(
    items: Iterable[Mapping[str, Any]],
    investigate: Callable[[str], Any],
    *,
    policy_path: str | Path | None = None,
    pin_path: str | Path | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run only when the approved activation record opens the gate."""
    policy = load_release_decisions(policy_path, pin_path=pin_path)
    state = scheduled_state(policy)
    if not state["enabled"]:
        return {
            "trigger": "scheduled",
            "status": "NOT_ACTIVATED",
            "reason": state["reason"],
            "reasons": state.get("reasons", [state["reason"]]),
            "scheduled_live_enabled": False,
            "worker_result": None,
        }
    result = run_completion(items, investigate, **kwargs)
    return {
        **result,
        "trigger": "scheduled",
        "status": "SCHEDULED_RUN",
        "scheduled_live_enabled": True,
    }
