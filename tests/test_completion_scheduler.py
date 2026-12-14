"""Tests for the scheduler-ready completion activation gate."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from openfooty_agents.execution.completion_scheduler import (
    CompletionPolicyError,
    load_release_decisions,
    run_operator_completion,
    run_scheduled_completion,
    scheduled_state,
)


def _pin(policy, tmp_path):
    body = {key: value for key, value in policy.items() if key != "policy_sha256"}
    path = tmp_path / "decisions.json"
    pin = tmp_path / "decisions.pin.json"
    path.write_text(json.dumps(policy), encoding="utf-8")
    pin.write_text(json.dumps({
        "sha256": hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
    }), encoding="utf-8")
    return path, pin


def _policy(**overrides):
    policy = {
        "policy_version": "openfooty-release-decisions-v1",
        "gemini_live": {
            "g1a_status": "APPROVED",
            "g1b_status": "APPROVED",
            "g1c_status": "BLOCKED",
            "scheduled_live_enabled": False,
            "activation": {},
        },
    }
    policy["gemini_live"].update(overrides)
    return policy


def _worker(items, investigate, **kwargs):
    return {"summary": {"items": len(list(items))}, "candidates": []}


def test_default_policy_does_not_activate_scheduling():
    assert scheduled_state(_policy()) == {
        "enabled": False,
        "reason": "scheduled_live_disabled",
    }


def test_g1c_and_threshold_and_kpi_are_all_required(tmp_path):
    assert scheduled_state(_policy(scheduled_live_enabled=True))["reason"] == "g1c_not_approved"
    assert scheduled_state(_policy(
        scheduled_live_enabled=True, g1c_status="APPROVED", activation={}
    ))["reason"] == "approved_threshold_record_missing"
    assert scheduled_state(_policy(
        scheduled_live_enabled=True,
        g1c_status="APPROVED",
        activation={"approved_threshold_record": "thresholds-v1"},
    ))["reason"] == "kpi_report_missing"
    assert scheduled_state(_policy(
        scheduled_live_enabled=True,
        g1c_status="APPROVED",
        activation={"approved_threshold_record": "thresholds-v1", "kpi_report": {"report": "kpi-v1"}},
    ))["enabled"] is True


def test_scheduled_trigger_returns_not_activated_and_does_not_call_worker(tmp_path):
    path, pin = _pin(_policy(), tmp_path)
    called = []
    result = run_scheduled_completion(
        [{"dataset": "standings", "field_name": "points"}],
        lambda prompt: None,
        policy_path=path,
        pin_path=pin,
        worker=lambda *args, **kwargs: called.append(args) or {},
    )
    assert result["status"] == "NOT_ACTIVATED"
    assert result["reason"] == "scheduled_live_disabled"
    assert result["scheduled_live_enabled"] is False
    assert called == []


def test_environment_variable_cannot_open_the_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("SCHEDULED_LIVE_ENABLED", "true")
    path, pin = _pin(_policy(), tmp_path)
    result = run_scheduled_completion(
        [], lambda prompt: None, policy_path=path, pin_path=pin, worker=_worker
    )
    assert result["status"] == "NOT_ACTIVATED"


def test_operator_and_activated_scheduled_trigger_share_one_worker(tmp_path):
    calls = []

    def worker(items, investigate, **kwargs):
        calls.append(list(items))
        return {"summary": {"items": len(list(items))}, "candidates": []}

    operator = run_operator_completion([{"field_name": "points"}], lambda prompt: None, worker=worker)
    assert operator["status"] == "OPERATOR_RUN"
    assert operator["trigger"] == "operator"

    path, pin = _pin(_policy(
        scheduled_live_enabled=True,
        g1c_status="APPROVED",
        activation={"approved_threshold_record": "thresholds-v1", "kpi_report": {"report": "kpi-v1"}},
    ), tmp_path)
    scheduled = run_scheduled_completion(
        [{"field_name": "points"}], lambda prompt: None,
        policy_path=path, pin_path=pin, worker=worker,
    )
    assert scheduled["status"] == "SCHEDULED_RUN"
    assert scheduled["scheduled_live_enabled"] is True
    assert len(calls) == 2


def test_missing_pin_and_tampered_policy_fail_closed(tmp_path):
    with pytest.raises(CompletionPolicyError, match="pin is missing"):
        load_release_decisions(tmp_path / "decisions.json", pin_path=tmp_path / "missing.pin.json")
    policy = _policy()
    path, pin = _pin(policy, tmp_path)
    policy["gemini_live"]["scheduled_live_enabled"] = True
    path.write_text(json.dumps(policy), encoding="utf-8")
    with pytest.raises(CompletionPolicyError, match="does not match its pin"):
        load_release_decisions(path, pin_path=pin)
