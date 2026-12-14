"""Tests for the scheduler-ready completion activation gate."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openfooty_agents.execution.completion_scheduler import (
    CompletionPolicyError,
    load_release_decisions,
    run_operator_completion,
    run_scheduled_completion,
    scheduled_state,
)


def _pin(policy, directory: Path):
    body = {key: value for key, value in policy.items() if key != "policy_sha256"}
    path = directory / "decisions.json"
    pin = directory / "decisions.pin.json"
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


class CompletionSchedulerTests(unittest.TestCase):
    def test_default_policy_does_not_activate_scheduling(self):
        self.assertEqual(scheduled_state(_policy()), {
            "enabled": False,
            "reason": "scheduled_live_disabled",
        })

    def test_g1c_and_threshold_and_kpi_are_all_required(self):
        self.assertEqual(
            scheduled_state(_policy(scheduled_live_enabled=True))["reason"],
            "g1c_not_approved",
        )
        self.assertEqual(
            scheduled_state(_policy(
                scheduled_live_enabled=True, g1c_status="APPROVED", activation={}
            ))["reason"],
            "approved_threshold_record_missing",
        )
        self.assertEqual(
            scheduled_state(_policy(
                scheduled_live_enabled=True,
                g1c_status="APPROVED",
                activation={"approved_threshold_record": "thresholds-v1"},
            ))["reason"],
            "kpi_report_missing",
        )
        self.assertTrue(scheduled_state(_policy(
            scheduled_live_enabled=True,
            g1c_status="APPROVED",
            activation={"approved_threshold_record": "thresholds-v1", "kpi_report": {"report": "kpi-v1"}},
        ))["enabled"])

    def test_scheduled_trigger_returns_not_activated_and_does_not_call_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            path, pin = _pin(_policy(), Path(directory))
            called = []
            result = run_scheduled_completion(
                [{"dataset": "standings", "field_name": "points"}],
                lambda prompt: None,
                policy_path=path,
                pin_path=pin,
                worker=lambda *args, **kwargs: called.append(args) or {},
            )
            self.assertEqual(result["status"], "NOT_ACTIVATED")
            self.assertEqual(result["reason"], "scheduled_live_disabled")
            self.assertFalse(result["scheduled_live_enabled"])
            self.assertEqual(called, [])

    def test_environment_variable_cannot_open_the_gate(self):
        with mock.patch.dict(os.environ, {"SCHEDULED_LIVE_ENABLED": "true"}):
            with tempfile.TemporaryDirectory() as directory:
                path, pin = _pin(_policy(), Path(directory))
                result = run_scheduled_completion(
                    [], lambda prompt: None, policy_path=path, pin_path=pin, worker=_worker
                )
                self.assertEqual(result["status"], "NOT_ACTIVATED")

    def test_operator_and_activated_scheduled_trigger_share_one_worker(self):
        calls = []

        def worker(items, investigate, **kwargs):
            calls.append(list(items))
            return {"summary": {"items": len(list(items))}, "candidates": []}

        operator = run_operator_completion([{"field_name": "points"}], lambda prompt: None, worker=worker)
        self.assertEqual(operator["status"], "OPERATOR_RUN")
        self.assertEqual(operator["trigger"], "operator")

        with tempfile.TemporaryDirectory() as directory:
            path, pin = _pin(_policy(
                scheduled_live_enabled=True,
                g1c_status="APPROVED",
                activation={"approved_threshold_record": "thresholds-v1", "kpi_report": {"report": "kpi-v1"}},
            ), Path(directory))
            scheduled = run_scheduled_completion(
                [{"field_name": "points"}], lambda prompt: None,
                policy_path=path, pin_path=pin, worker=worker,
            )
            self.assertEqual(scheduled["status"], "SCHEDULED_RUN")
            self.assertTrue(scheduled["scheduled_live_enabled"])
            self.assertEqual(len(calls), 2)

    def test_missing_pin_and_tampered_policy_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(CompletionPolicyError, "pin is missing"):
                load_release_decisions(root / "decisions.json", pin_path=root / "missing.pin.json")
            policy = _policy()
            path, pin = _pin(policy, root)
            policy["gemini_live"]["scheduled_live_enabled"] = True
            path.write_text(json.dumps(policy), encoding="utf-8")
            with self.assertRaisesRegex(CompletionPolicyError, "does not match its pin"):
                load_release_decisions(path, pin_path=pin)


if __name__ == "__main__":
    unittest.main()
