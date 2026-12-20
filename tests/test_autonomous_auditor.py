import json
import base64
import os
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch

from openfooty_agents.coordinator.autonomous_auditor import audit_and_submit_review, _model_review, _parse_review, _safe_provider_failure, _live_review_fallback_eligible
from openfooty_agents.coordinator.merge_gate import MergePolicy
from openfooty_agents.providers.http_adapters import ModelResponse, ProviderError
from openfooty_agents.providers.nvidia_decisions import RiskAssessment
from openfooty_agents.providers.routing import FailureKind


HEAD = "a" * 40


def policy(**changes):
    value = MergePolicy(
        version="test-v1", enabled=True, dry_run=False,
        allowed_repositories=("owner/repo",), allowed_base_branches=("main",),
        required_checks=("unit-tests",), auditor_logins=("CyGhJa002",),
        owner_logins=(), high_risk_prefixes=("config/",),
    )
    from dataclasses import replace
    return replace(value, **changes)


class FakeAPI:
    def __init__(self, login="CyGhJa002", reviews=None, files=None):
        self.login = login
        self.reviews = reviews or []
        self.files = files or [{"filename": "src/app.py", "patch": "@@ -1 +1 @@\n-old\n+new"}]
        self.calls = []

    def get(self, path):
        if path == "/user":
            return {"login": self.login}
        if "/contents/" in path:
            return {"encoding": "base64", "content": base64.b64encode(b"current full file: handled_error = True\\n").decode()}
        return {
            "state": "open", "draft": False, "merged": False,
            "head": {"sha": HEAD}, "user": {"login": "task-publisher"},
            "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
            "number": 7, "title": "Scoped change", "body": "Implement the task",
        }

    def pages(self, path):
        return self.reviews if path.endswith("/reviews?per_page=100") else self.files

    def request(self, method, url, payload=None):
        self.calls.append((method, url, payload))
        return {}, {}


def _prompt_payload(prompt):
    """The JSON object in the prompt, found without assuming the first brace opens it."""
    for position, character in enumerate(prompt):
        if character != "{":
            continue
        try:
            return json.loads(prompt[position:])
        except json.JSONDecodeError:
            continue
    raise AssertionError("prompt carries no JSON payload")


class AutonomousAuditorTests(unittest.TestCase):
    def test_transient_provider_failure_is_retried_once_after_retry_after(self):
        response = ModelResponse(
            provider="gemini", model="gemini-text",
            text='{"decision":"approve","summary":"No defects","findings":[]}',
        )
        failure = ProviderError(
            "gemini", FailureKind.TRANSIENT, 503, retry_after_seconds=3,
        )
        with patch(
            "openfooty_agents.coordinator.autonomous_auditor.generate_with_fallback",
            side_effect=[failure, response],
        ) as generate, patch(
            "openfooty_agents.coordinator.autonomous_auditor.time.sleep",
        ) as sleep:
            model, review = _model_review("review exact diff", "gemini")
        self.assertEqual((model, review["decision"]), ("gemini-text", "approve"))
        self.assertEqual(generate.call_count, 2)
        sleep.assert_called_once_with(3.0)

    def test_malformed_provider_review_is_classified_as_invalid_output(self):
        response = ModelResponse(
            provider="cloudflare", model="cloudflare-review",
            text="not valid review JSON",
        )
        with patch(
            "openfooty_agents.coordinator.autonomous_auditor.generate_with_fallback",
            return_value=response,
        ) as generate, patch.dict(
            "os.environ",
            {"GEMINI_LIVE_REVIEW_FALLBACK_ENABLED": "false"},
        ):
            with self.assertRaises(ProviderError) as raised:
                _model_review("review exact diff", "cloudflare")
        self.assertEqual(raised.exception.kind, FailureKind.INVALID_OUTPUT)
        generate.assert_called_once()

    def test_persisted_non_transient_cooldown_is_not_retried(self):
        failure = ProviderError(
            "gemini", FailureKind.COOLDOWN, retry_after_seconds=3600,
            transient_cooldown=False,
        )
        with patch(
            "openfooty_agents.coordinator.autonomous_auditor.generate_with_fallback",
            side_effect=failure,
        ) as generate, patch(
            "openfooty_agents.coordinator.autonomous_auditor.time.sleep",
        ) as sleep, patch.dict("os.environ", {"GEMINI_FREE_MODELS": ""}):
            with self.assertRaises(ProviderError):
                _model_review("review exact diff", "gemini")
        generate.assert_called_once()
        sleep.assert_not_called()

    def test_transient_cooldown_is_normalized_as_transient_for_next_cycle(self):
        failure = ProviderError(
            "gemini", FailureKind.COOLDOWN, retry_after_seconds=60,
            transient_cooldown=True,
        )
        self.assertEqual(
            _safe_provider_failure("gemini", failure),
            "gemini_transient",
        )

    def test_fallback_failure_reports_the_provider_that_actually_failed(self):
        failure = ProviderError("gemini", FailureKind.CONFIGURATION)
        self.assertEqual(_safe_provider_failure("cloudflare", failure), "gemini_configuration")

    def test_fallback_eligibility_accepts_compatible_provider_exception(self):
        class CompatibleProviderError(Exception):
            provider = "cloudflare"
            kind = "transient"
            status_code = 503
        self.assertTrue(_live_review_fallback_eligible(CompatibleProviderError(), "cloudflare"))

    def test_a_distinct_reviewer_lane_never_borrows_the_gemini_live_endpoint(self):
        from unittest.mock import patch

        transient = ProviderError("nvidia", FailureKind.TRANSIENT, 503)
        with patch.dict("os.environ", {
            "GEMINI_FREE_MODELS": "gemini-4-live",
            "GEMINI_ZERO_COST_CONFIRMED": "true",
        }), patch(
            "openfooty_agents.coordinator.autonomous_auditor.generate_with_fallback",
            side_effect=transient,
        ), patch(
            "openfooty_agents.providers.live_api.generate_live_text",
            new_callable=AsyncMock,
        ) as live:
            with self.assertRaises(ProviderError):
                _model_review("review this exact diff", "nvidia")

        live.assert_not_awaited()
        self.assertFalse(_live_review_fallback_eligible(transient, "nvidia"))

    def test_live_retry_accepts_compatible_provider_exception(self):
        class CompatibleProviderError(Exception):
            provider = "gemini"
            kind = "quota_exhausted"
            status_code = 429
        self.assertTrue(_live_review_fallback_eligible(CompatibleProviderError(), "gemini"))

    def test_provider_failure_metadata_is_read_from_compatible_sdk_exception(self):
        class CompatibleProviderError(Exception):
            provider = "gemini_live"
            kind = "quota_exhausted"
            status_code = 429
        self.assertEqual(
            _safe_provider_failure("cloudflare", CompatibleProviderError()),
            "gemini_live_quota_exhausted_429",
        )

    def test_low_risk_pr_is_approved_by_separate_identity_after_model_pass(self):
        read_api = FakeAPI(login="merge-actor")
        reviewer_api = FakeAPI()
        review = {"decision": "approve", "summary": "No defects found", "findings": []}
        with patch("openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
                   return_value=("cloudflare", "gemini")), \
             patch("openfooty_agents.coordinator.autonomous_auditor._model_review",
                   return_value=("review-model", review)) as model:
            result = audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                publisher_logins=("Cyber-Ghorst",),
            )
        self.assertEqual(result["decision"], "approved")
        self.assertEqual(model.call_count, 1)
        self.assertEqual(reviewer_api.calls[0][2]["event"], "APPROVE")
        self.assertEqual(reviewer_api.calls[0][2]["commit_id"], HEAD)

    def test_submitted_review_states_what_was_checked(self):
        # An approval with no body tells a human nothing about the evidence.
        read_api = FakeAPI(login="merge-actor")
        reviewer_api = FakeAPI()
        review = {"decision": "approve", "summary": "No defects found", "findings": []}
        with patch("openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
                   return_value=("cloudflare",)), \
             patch("openfooty_agents.coordinator.autonomous_auditor._model_review",
                   return_value=("review-model", review)):
            result = audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                publisher_logins=("Cyber-Ghorst",),
            )
        body = reviewer_api.calls[0][2]["body"]
        self.assertTrue(body.strip(), "the review body must not be empty")
        self.assertIn(HEAD, body)
        self.assertIn("Model passes:", body)
        self.assertIn("cloudflare/review-model=approve", body)
        self.assertEqual(result["body_bytes"], len(body.encode("utf-8")))
        self.assertGreater(result["body_bytes"], 0)


    def test_model_receives_complete_current_file_context(self):
        read_api = FakeAPI(login="merge-actor")
        reviewer_api = FakeAPI()
        review = {"decision": "approve", "summary": "No defects found", "findings": []}
        captured = []
        def capture(prompt, provider, **kwargs):
            captured.append(prompt)
            return "review-model", review
        with patch("openfooty_agents.coordinator.autonomous_auditor.providers_for_role", return_value=("cloudflare",)):
            with patch("openfooty_agents.coordinator.autonomous_auditor._model_review", side_effect=capture):
                audit_and_submit_review(
                    read_api, reviewer_api, "owner/repo", 7, policy(),
                    expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                )
        self.assertEqual(len(captured), 1)
        self.assertIn("current_file_context", captured[0])
        self.assertIn("current full file: handled_error = True", captured[0])
        self.assertIn("Never report a defect that is contradicted by the supplied current file", captured[0])

    def test_high_risk_requires_two_distinct_provider_reviews(self):
        read_api = FakeAPI(login="merge-actor", files=[{"filename": "config/runtime.json", "patch": "@@ -1 +1 @@\n-old\n+new"}])
        reviewer_api = FakeAPI()
        review = {"decision": "approve", "summary": "No defects found", "findings": []}
        with patch("openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
                   return_value=("cloudflare", "gemini")), \
             patch("openfooty_agents.coordinator.autonomous_auditor._model_review",
                   side_effect=[("cf-model", review), ("gemini-model", review)]) as model:
            result = audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                publisher_logins=("Cyber-Ghorst",),
            )
        self.assertTrue(result["high_risk"])
        self.assertEqual(model.call_count, 2)
        self.assertEqual(result["providers"], ["cloudflare", "gemini"])
        self.assertFalse(result["independence_degraded"])
        self.assertEqual(reviewer_api.calls[0][2]["event"], "APPROVE")

    HIGH_RISK_FILES = [{"filename": "config/runtime.json", "patch": "@@ -1 +1 @@\\n-old\\n+new"}]

    def test_high_risk_lane_fails_over_to_ready_third_provider_without_reusing_other_lane(self):
        from openfooty_agents.coordinator.autonomous_auditor import _required_lane

        clean = {"decision": "approve", "summary": "No defects", "findings": []}
        transient = ProviderError("gemini", FailureKind.TRANSIENT, 503)
        readiness = [
            {"provider": "cloudflare", "configured": True},
            {"provider": "gemini", "configured": True},
            {"provider": "nvidia", "configured": True},
            {"provider": "openrouter", "configured": False},
        ]
        with patch.dict(
            os.environ,
            {"OPENFOOTY_AUDITOR_FALLBACK_PROVIDERS": "nvidia"},
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor.qualification_pairs",
            return_value=readiness,
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("cloudflare", "gemini", "nvidia", "openrouter"),
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=[transient, ("nvidia-free-model", clean)],
        ) as review:
            provider, model, result = _required_lane(
                "review exact diff", "gemini",
                excluded_providers=("cloudflare",),
            )

        self.assertEqual((provider, model), ("nvidia", "nvidia-free-model"))
        self.assertEqual(result["decision"], "approve")
        self.assertEqual(
            [call.args[1] for call in review.call_args_list],
            ["gemini", "nvidia"],
        )

    def test_a_lane_that_reports_another_provider_names_both_in_the_failure_code(self):
        from openfooty_agents.coordinator.autonomous_auditor import _required_lane

        rescued = ProviderError("gemini", FailureKind.COOLDOWN, transient_cooldown=True)
        primary = ProviderError("gemini", FailureKind.TRANSIENT, 503)
        with patch.dict(
            os.environ, {"OPENFOOTY_AUDITOR_FALLBACK_PROVIDERS": "nvidia"},
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor.qualification_pairs",
            return_value=[{"provider": "nvidia", "configured": True}],
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("cloudflare", "gemini", "nvidia"),
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=[primary, rescued],
        ):
            with self.assertRaises(ValueError) as raised:
                _required_lane("review exact diff", "gemini", excluded_providers=("cloudflare",))

        code = str(raised.exception)
        self.assertEqual(
            code,
            "auditor_provider_unavailable_gemini_transient_503_nvidia_via_gemini_transient",
        )

    def test_a_lane_failure_records_a_structured_diagnostic_without_payloads(self):
        from openfooty_agents.coordinator.autonomous_auditor import _required_lane

        failure = ProviderError("nvidia", FailureKind.TRANSIENT, 503)
        with patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=failure,
        ):
            with self.assertLogs(
                "openfooty_agents.coordinator.autonomous_auditor", level="WARNING",
            ) as logs:
                with self.assertRaises(ValueError):
                    _required_lane("review exact diff", "nvidia")

        line = "\n".join(logs.output)
        self.assertIn("OPENFOOTY_AUDITOR_LANE_DIAGNOSTIC candidate=nvidia", line)
        self.assertIn("failure=nvidia_transient_503", line)
        self.assertNotIn("review exact diff", line)

    def test_high_risk_lane_requires_explicit_fallback_qualification_allowlist(self):
        from openfooty_agents.coordinator.autonomous_auditor import _qualified_auditor_fallbacks

        readiness = [{"provider": "nvidia", "configured": True}]
        with patch.dict(os.environ, {}, clear=False), patch(
            "openfooty_agents.coordinator.autonomous_auditor.qualification_pairs",
            return_value=readiness,
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("cloudflare", "gemini", "nvidia"),
        ):
            os.environ.pop("OPENFOOTY_AUDITOR_FALLBACK_PROVIDERS", None)
            self.assertEqual(_qualified_auditor_fallbacks(("cloudflare", "gemini")), ())

    def test_high_risk_lane_does_not_fail_over_to_other_mandatory_lane(self):
        from openfooty_agents.coordinator.autonomous_auditor import _required_lane

        transient = ProviderError("gemini", FailureKind.TRANSIENT, 503)
        readiness = [
            {"provider": "cloudflare", "configured": True},
            {"provider": "gemini", "configured": True},
        ]
        with patch(
            "openfooty_agents.coordinator.autonomous_auditor.qualification_pairs",
            return_value=readiness,
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("cloudflare", "gemini"),
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=transient,
        ) as review:
            with self.assertRaisesRegex(ValueError, "auditor_provider_unavailable"):
                _required_lane(
                    "review exact diff", "gemini",
                    excluded_providers=("cloudflare",),
                )
        self.assertEqual(review.call_count, 1)
        self.assertEqual(review.call_args.args[1], "gemini")

    def _degraded_review(self, reviewer_api, read_api):
        clean = {"decision": "approve", "summary": "No defects", "findings": []}
        with patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("cloudflare", "gemini"),
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=[("gemini-4-live", clean), ("gemini-text-model", clean)],
        ):
            return audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                publisher_logins=("Cyber-Ghorst",),
            )

    def test_degraded_high_risk_independence_is_blocked_without_owner_approval(self):
        read_api = FakeAPI(login="merge-actor", files=self.HIGH_RISK_FILES)
        reviewer_api = FakeAPI()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OPENFOOTY_HIGH_RISK_DEGRADED_INDEPENDENCE_APPROVED", None)
            with self.assertRaises(ValueError) as raised:
                self._degraded_review(reviewer_api, read_api)
        self.assertEqual(str(raised.exception), "high_risk_independence_degraded")
        self.assertEqual(reviewer_api.calls, [], "an unearned approval must never be submitted")

    def test_owner_approval_allows_the_degraded_review_with_a_notice(self):
        read_api = FakeAPI(login="merge-actor", files=self.HIGH_RISK_FILES)
        reviewer_api = FakeAPI()
        with patch.dict(
            os.environ,
            {"OPENFOOTY_HIGH_RISK_DEGRADED_INDEPENDENCE_APPROVED": "true"},
        ):
            result = self._degraded_review(reviewer_api, read_api)
        self.assertEqual(result["providers"], ["gemini_live", "gemini"])
        self.assertTrue(result["independence_degraded"])
        body = reviewer_api.calls[0][2]["body"]
        self.assertIn("independent-provider diversity was unavailable", body)
        self.assertIn("TEMPORARY FALLBACK NOTICE", body)
        # The notice has to name the provider that actually served both passes,
        # or it misreports the review it is attached to.
        self.assertIn("both high-risk review passes used gemini models", body)

    def test_two_distinct_providers_never_need_the_owner_approval(self):
        read_api = FakeAPI(login="merge-actor", files=self.HIGH_RISK_FILES)
        reviewer_api = FakeAPI()
        clean = {"decision": "approve", "summary": "No defects", "findings": []}
        with patch.dict(os.environ, {}, clear=False), patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("cloudflare", "gemini"),
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=[("cf-model", clean), ("gemini-model", clean)],
        ):
            os.environ.pop("OPENFOOTY_HIGH_RISK_DEGRADED_INDEPENDENCE_APPROVED", None)
            result = audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
            )
        self.assertFalse(result["independence_degraded"])
        self.assertEqual(reviewer_api.calls[0][2]["event"], "APPROVE")

    def test_low_risk_single_provider_review_is_not_held_to_independence(self):
        read_api = FakeAPI(login="merge-actor")
        reviewer_api = FakeAPI()
        clean = {"decision": "approve", "summary": "No defects", "findings": []}
        with patch.dict(os.environ, {}, clear=False), patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("gemini",),
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=[("gemini-text-model", clean)],
        ):
            os.environ.pop("OPENFOOTY_HIGH_RISK_DEGRADED_INDEPENDENCE_APPROVED", None)
            result = audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
            )
        self.assertFalse(result["high_risk"])
        self.assertFalse(result["independence_degraded"])
        self.assertEqual(reviewer_api.calls[0][2]["event"], "APPROVE")

    def test_decider_unsafe_withholds_an_otherwise_clean_high_risk_approval(self):
        read_api = FakeAPI(login="merge-actor", files=self.HIGH_RISK_FILES)
        reviewer_api = FakeAPI()
        clean = {"decision": "approve", "summary": "No defects", "findings": []}
        unsafe = RiskAssessment("unsafe", 0.004, "answered in 16.6s")
        with patch(
            "openfooty_agents.providers.nvidia_decisions.enabled",
            return_value=True,
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("cloudflare", "gemini"),
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=[("cf-model", clean), ("gemini-model", clean)],
        ), patch(
            "openfooty_agents.providers.nvidia_decisions.assess",
            return_value=unsafe,
        ) as decider:
            result = audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
            )
        self.assertEqual(result["decision"], "changes_requested")
        self.assertEqual(reviewer_api.calls[0][2]["event"], "REQUEST_CHANGES")
        body = reviewer_api.calls[0][2]["body"]
        self.assertIn("Decider: unsafe to merge without a human", body)
        # The probability, not just the phrase: a stub that never produced an
        # assessment would fail here.
        self.assertIn("p=0.004", body)
        self.assertIn("The approval is withheld", body)
        self.assertEqual(result["decider"], "unsafe")
        self.assertEqual(decider.call_count, 1)

    def test_an_unknown_reading_is_recorded_so_off_and_unknown_differ(self):
        read_api = FakeAPI(login="merge-actor", files=self.HIGH_RISK_FILES)
        reviewer_api = FakeAPI()
        clean = {"decision": "approve", "summary": "No defects", "findings": []}
        unknown = RiskAssessment("unknown", detail="endpoint returned 503")
        with patch(
            "openfooty_agents.providers.nvidia_decisions.enabled",
            return_value=True,
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("cloudflare", "gemini"),
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=[("cf-model", clean), ("gemini-model", clean)],
        ), patch(
            "openfooty_agents.providers.nvidia_decisions.assess",
            return_value=unknown,
        ):
            result = audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
            )
        body = reviewer_api.calls[0][2]["body"]
        self.assertIn("Decider: no verdict (endpoint returned 503)", body)
        self.assertEqual(result["decision"], "approved")
        self.assertEqual(result["decider"], "unknown")

    def test_a_raising_decider_leaves_the_approval_alone(self):
        read_api = FakeAPI(login="merge-actor", files=self.HIGH_RISK_FILES)
        reviewer_api = FakeAPI()
        clean = {"decision": "approve", "summary": "No defects", "findings": []}
        with patch(
            "openfooty_agents.providers.nvidia_decisions.enabled",
            return_value=True,
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("cloudflare", "gemini"),
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=[("cf-model", clean), ("gemini-model", clean)],
        ), patch(
            "openfooty_agents.providers.nvidia_decisions.assess",
            side_effect=RuntimeError("boom"),
        ):
            result = audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
            )
        self.assertEqual(result["decision"], "approved")
        self.assertEqual(reviewer_api.calls[0][2]["event"], "APPROVE")

    def test_decider_is_not_consulted_while_its_flag_is_off(self):
        read_api = FakeAPI(login="merge-actor", files=self.HIGH_RISK_FILES)
        reviewer_api = FakeAPI()
        clean = {"decision": "approve", "summary": "No defects", "findings": []}
        with patch(
            "openfooty_agents.providers.nvidia_decisions.enabled",
            return_value=False,
        ) as flag, patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("cloudflare", "gemini"),
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=[("cf-model", clean), ("gemini-model", clean)],
        ), patch(
            "openfooty_agents.providers.nvidia_decisions.assess",
        ) as decider:
            result = audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
            )
        self.assertEqual(result["decision"], "approved")
        self.assertTrue(flag.called)
        self.assertFalse(decider.called)

    def test_high_risk_does_not_approve_if_either_model_finds_a_defect(self):
        read_api = FakeAPI(login="merge-actor", files=[{"filename": "config/runtime.json", "patch": "@@ -1 +1 @@\n-old\n+new"}])
        reviewer_api = FakeAPI()
        clean = {"decision": "approve", "summary": "No defects", "findings": []}
        defect = {"decision": "request_changes", "summary": "Unsafe default", "findings": [
            {"severity": "high", "path": "config/runtime.json", "line": 1, "detail": "Unsafe default."}
        ]}
        with patch("openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
                   return_value=("cloudflare", "gemini")), \
             patch("openfooty_agents.coordinator.autonomous_auditor._model_review",
                   side_effect=[("cf-model", clean), ("gemini-model", defect)]):
            result = audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                publisher_logins=("Cyber-Ghorst",),
            )
        self.assertEqual(result["decision"], "changes_requested")
        self.assertEqual(reviewer_api.calls[0][2]["event"], "REQUEST_CHANGES")

    def test_high_risk_fails_closed_without_both_approved_providers(self):
        read_api = FakeAPI(login="merge-actor", files=[{"filename": "config/runtime.json", "patch": "@@ -1 +1 @@\n-old\n+new"}])
        with patch("openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
                   return_value=("gemini",)), \
             patch("openfooty_agents.coordinator.autonomous_auditor._model_review") as model:
            with self.assertRaisesRegex(ValueError, "two_approved_model_providers"):
                audit_and_submit_review(
                    read_api, FakeAPI(), "owner/repo", 7, policy(),
                    expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                )
        model.assert_not_called()

    def test_wrong_auditor_token_identity_fails_before_model_call(self):
        with patch("openfooty_agents.coordinator.autonomous_auditor._model_review") as model:
            with self.assertRaisesRegex(ValueError, "identity_mismatch"):
                audit_and_submit_review(
                    FakeAPI(login="merge-actor"), FakeAPI(login="Cyber-Ghorst"), "owner/repo", 7, policy(),
                    expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                    publisher_logins=("Cyber-Ghorst",),
                )
        model.assert_not_called()

    def test_publisher_identity_cannot_be_used_as_auditor(self):
        with patch("openfooty_agents.coordinator.autonomous_auditor._model_review") as model:
            with self.assertRaisesRegex(ValueError, "not_independent"):
                audit_and_submit_review(
                    FakeAPI(login="merge-actor"), FakeAPI(login="CyGhJa002"),
                    "owner/repo", 7, policy(), expected_auditor_login="CyGhJa002",
                    executor_login="task-publisher", publisher_logins=("CyGhJa002",),
                )
        model.assert_not_called()

    def test_existing_exact_head_review_is_not_duplicated(self):
        read_api = FakeAPI(login="merge-actor", reviews=[{
            "user": {"login": "CyGhJa002"}, "commit_id": HEAD,
            "state": "APPROVED", "submitted_at": "2026-12-09T00:00:00Z",
        }])
        with patch("openfooty_agents.coordinator.autonomous_auditor._model_review") as model:
            result = audit_and_submit_review(
                read_api, FakeAPI(), "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
            )
        self.assertEqual(result["status"], "already_reviewed")
        model.assert_not_called()

    def test_model_cannot_request_changes_without_a_concrete_finding(self):
        with self.assertRaisesRegex(ValueError, "without_findings"):
            _parse_review('{"decision":"request_changes","summary":"Unsafe","findings":[]}')

    def test_incomplete_diff_fails_closed(self):
        read_api = FakeAPI(login="merge-actor", files=[{"filename": "src/app.py"}])
        with patch("openfooty_agents.coordinator.autonomous_auditor._model_review") as model:
            with self.assertRaisesRegex(ValueError, "diff_incomplete"):
                audit_and_submit_review(
                    read_api, FakeAPI(), "owner/repo", 7, policy(),
                    expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                )
        model.assert_not_called()


    def test_high_risk_provider_failure_is_normalized_without_raw_error(self):
        read_api = FakeAPI(
            login="merge-actor",
            files=[{"filename": ".github/workflows/release.yml", "patch": "@@ -1 +1 @@\\n-old\\n+new"}],
        )
        with patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("cloudflare", "gemini"),
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=ProviderError("cloudflare", FailureKind.QUOTA_EXHAUSTED, 429),
        ):
            with self.assertRaisesRegex(
                ValueError, "^auditor_provider_unavailable_cloudflare_quota_exhausted_429$"
            ) as caught:
                audit_and_submit_review(
                    read_api, FakeAPI(), "owner/repo", 7, policy(),
                    expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                )
        self.assertNotIn("private provider payload", str(caught.exception))

    def test_low_risk_provider_failures_are_normalized_without_raw_errors(self):
        read_api = FakeAPI(login="merge-actor")
        with patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("cloudflare", "gemini"),
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=[
                ProviderError("cloudflare", FailureKind.QUOTA_EXHAUSTED, 429),
                ProviderError("gemini", FailureKind.PERMISSION, 403),
            ],
        ):
            with self.assertRaisesRegex(
                ValueError, "^auditor_model_unavailable_cloudflare_quota_exhausted_429_gemini_permission_403$"
            ) as caught:
                audit_and_submit_review(
                    read_api, FakeAPI(), "owner/repo", 7, policy(),
                    expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                )
        self.assertNotIn("private", str(caught.exception))


    def test_high_risk_fails_closed_when_second_provider_is_unavailable(self):
        read_api = FakeAPI(
            login="merge-actor",
            files=[{"filename": "config/runtime.json", "patch": "@@ -1 +1 @@\\n-old\\n+new"}],
        )
        reviewer_api = FakeAPI()
        clean = {"decision": "approve", "summary": "No defects", "findings": []}
        with patch(
            "openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
            return_value=("cloudflare", "gemini"),
        ), patch(
            "openfooty_agents.coordinator.autonomous_auditor._model_review",
            side_effect=[
                ("cf-model", clean),
                ProviderError("gemini", FailureKind.PERMISSION, 403),
            ],
        ) as model:
            with self.assertRaisesRegex(
                ValueError, "^auditor_provider_unavailable_gemini_permission_403$"
            ):
                audit_and_submit_review(
                    read_api, reviewer_api, "owner/repo", 7, policy(),
                    expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                    publisher_logins=("Cyber-Ghorst",),
                )
        self.assertEqual(model.call_count, 2)
        self.assertEqual(reviewer_api.calls, [])



class GeminiLiveReviewFallbackTests(unittest.TestCase):
    def test_transient_text_endpoint_failure_uses_allowlisted_live_review(self):
        live_response = ModelResponse(
            provider="gemini", model="gemini-4-live",
            text='{"decision":"approve","summary":"No defects found","findings":[]}',
        )
        with patch.dict("os.environ", {
            "GEMINI_FREE_MODELS": "gemini-4-live,gemini-3.8-live",
            "GEMINI_ZERO_COST_CONFIRMED": "true",
        }), patch(
            "openfooty_agents.coordinator.autonomous_auditor.generate_with_fallback",
            side_effect=ProviderError("gemini", FailureKind.COOLDOWN, retry_after_seconds=60, transient_cooldown=True),
        ), patch(
            "openfooty_agents.providers.live_api.generate_live_text",
            new_callable=AsyncMock, return_value=live_response,
        ) as live:
            model, review = _model_review("review this exact diff", "gemini")
        self.assertEqual(model, "gemini-4-live")
        self.assertEqual(review["decision"], "approve")
        self.assertIn("Return only a JSON object", live.await_args.args[0])
        self.assertEqual(live.await_args.kwargs["timeout_seconds"], 60)

    def test_persisted_cooldown_does_not_bypass_to_live_endpoint(self):
        with patch(
            "openfooty_agents.coordinator.autonomous_auditor.generate_with_fallback",
            side_effect=ProviderError("gemini", FailureKind.COOLDOWN, retry_after_seconds=3600),
        ), patch(
            "openfooty_agents.providers.live_api.generate_live_text",
            new_callable=AsyncMock,
        ) as live:
            with self.assertRaises(ProviderError):
                _model_review("review this exact diff", "gemini")
        live.assert_not_awaited()

    def test_gemini_quota_exhaustion_uses_separately_quota_checked_live_endpoint(self):
        live_response = ModelResponse(
            provider="gemini", model="gemini-4-live",
            text='{"decision":"approve","summary":"No defects found","findings":[]}',
        )
        with patch.dict("os.environ", {
            "GEMINI_FREE_MODELS": "gemini-4-live,gemini-3.8-live",
            "GEMINI_ZERO_COST_CONFIRMED": "true",
        }), patch(
            "openfooty_agents.coordinator.autonomous_auditor.generate_with_fallback",
            side_effect=ProviderError("gemini", FailureKind.QUOTA_EXHAUSTED, 429),
        ), patch(
            "openfooty_agents.providers.live_api.generate_live_text",
            new_callable=AsyncMock, return_value=live_response,
        ) as live:
            model, review = _model_review("review this exact diff", "gemini")
        self.assertEqual(model, "gemini-4-live")
        self.assertEqual(review["decision"], "approve")
        live.assert_awaited_once()

    def test_cloudflare_quota_failure_uses_gemini_live_fallback(self):
        live_response = ModelResponse(
            provider="gemini", model="gemini-4-live",
            text='{"decision":"approve","summary":"No defects found","findings":[]}',
        )
        with patch.dict("os.environ", {
            "GEMINI_FREE_MODELS": "gemini-4-live",
            "GEMINI_ZERO_COST_CONFIRMED": "true",
        }), patch(
            "openfooty_agents.coordinator.autonomous_auditor.generate_with_fallback",
            side_effect=ProviderError("cloudflare", FailureKind.QUOTA_EXHAUSTED, 429),
        ), patch(
            "openfooty_agents.providers.live_api.generate_live_text",
            new_callable=AsyncMock, return_value=live_response,
        ) as live:
            model, review = _model_review("review this exact diff", "cloudflare")
        self.assertEqual(model, "gemini-4-live")
        self.assertEqual(review["decision"], "approve")
        live.assert_awaited_once()

    def test_live_fallback_can_be_disabled_explicitly(self):
        with patch.dict("os.environ", {"GEMINI_LIVE_REVIEW_FALLBACK_ENABLED": "false"}), patch(
            "openfooty_agents.coordinator.autonomous_auditor.generate_with_fallback",
            side_effect=ProviderError("cloudflare", FailureKind.TRANSIENT, 503),
        ), patch(
            "openfooty_agents.providers.live_api.generate_live_text",
            new_callable=AsyncMock,
        ) as live:
            with self.assertRaises(ProviderError):
                _model_review("review this exact diff", "cloudflare")
        live.assert_not_awaited()

    def test_invalid_live_review_json_fails_closed(self):
        live_response = ModelResponse(
            provider="gemini", model="gemini-4-live",
            text='{"decision":"approve","summary":"Looks good","findings":[{"severity":"high"}]}',
        )
        with patch.dict("os.environ", {
            "GEMINI_FREE_MODELS": "gemini-4-live,gemini-3.8-live",
            "GEMINI_ZERO_COST_CONFIRMED": "true",
        }), patch(
            "openfooty_agents.coordinator.autonomous_auditor.generate_with_fallback",
            side_effect=ProviderError("gemini", FailureKind.TRANSIENT, 503),
        ), patch(
            "openfooty_agents.providers.live_api.generate_live_text",
            new_callable=AsyncMock, return_value=live_response,
        ):
            with self.assertRaisesRegex(ValueError, "auditor_model_invalid_finding"):
                _model_review("review this exact diff", "gemini")


if __name__ == "__main__":
    unittest.main()


class TolerantReviewParsingTests(unittest.TestCase):
    """Benign model variation must not be reported as an unavailable auditor."""

    def test_extra_top_level_keys_are_accepted(self):
        raw = json.dumps({
            "decision": "approve", "summary": "Looks correct.",
            "findings": [], "confidence": 0.93,
        })
        parsed = _parse_review(raw)
        self.assertEqual(parsed["decision"], "approve")
        self.assertEqual(parsed["findings"], [])

    def test_missing_findings_defaults_to_empty(self):
        raw = json.dumps({"decision": "approve", "summary": "Looks correct."})
        self.assertEqual(_parse_review(raw)["findings"], [])

    def test_missing_decision_is_still_rejected(self):
        raw = json.dumps({"summary": "Looks correct."})
        with self.assertRaises(ValueError):
            _parse_review(raw)

    def test_json_wrapped_in_a_markdown_fence_is_accepted(self):
        raw = "```json\n" + json.dumps({"decision": "approve", "summary": "Looks correct."}) + "\n```"
        self.assertEqual(_parse_review(raw)["decision"], "approve")

    def test_null_findings_mean_no_findings(self):
        raw = json.dumps({"decision": "approve", "summary": "Looks correct.", "findings": None})
        self.assertEqual(_parse_review(raw)["findings"], [])

    def test_decision_case_and_severity_case_are_normalized(self):
        raw = json.dumps({
            "decision": "Request-Changes", "summary": "Issue.",
            "findings": [{"severity": "HIGH", "path": "a.py", "line": 3, "detail": "breaks"}],
        })
        parsed = _parse_review(raw)
        self.assertEqual(parsed["decision"], "request_changes")
        self.assertEqual(parsed["findings"][0]["severity"], "high")

    def test_github_style_decision_wording_is_accepted(self):
        raw = json.dumps({
            "decision": "changes_requested", "summary": "Issue.",
            "findings": [{"severity": "low", "path": "a.py", "line": 1, "detail": "typo"}],
        })
        self.assertEqual(_parse_review(raw)["decision"], "request_changes")

    def test_a_quoted_line_number_is_accepted(self):
        raw = json.dumps({
            "decision": "request_changes", "summary": "Issue.",
            "findings": [{"severity": "low", "path": "a.py", "line": "42", "detail": "typo"}],
        })
        self.assertEqual(_parse_review(raw)["findings"][0]["line"], 42)

    def test_unusable_content_is_still_rejected(self):
        for raw in (
            "not json at all",
            "```json\n{broken\n```",
            json.dumps({"decision": "approve", "summary": ""}),
            json.dumps({"decision": "maybe", "summary": "Unclear."}),
            json.dumps({"decision": "approve", "summary": "Ok.", "findings": [{"severity": "low", "path": "", "line": 1, "detail": "x"}]}),
            json.dumps({"decision": "approve", "summary": "Ok.", "findings": [{"severity": "low", "path": "a.py", "line": 0, "detail": "x"}]}),
            json.dumps({"decision": "request_changes", "summary": "Issue."}),
        ):
            with self.assertRaises(ValueError):
                _parse_review(raw)

    def test_a_bad_severity_is_still_rejected(self):
        raw = json.dumps({
            "decision": "request_changes", "summary": "Issue.",
            "findings": [{"severity": "blocker", "path": "a.py", "line": 1, "detail": "x"}],
        })
        with self.assertRaises(ValueError):
            _parse_review(raw)


class AcceptanceCriteriaAssessmentTests(unittest.TestCase):
    """A review must answer every criterion, and an unmet one cannot approve."""

    def test_an_unmet_criterion_forces_changes_even_when_the_diff_reads_clean(self):
        raw = json.dumps({
            "decision": "approve", "summary": "Diff is clean.",
            "findings": [],
            "criteria_assessment": [
                {"index": 1, "status": "met", "evidence": "adds the test"},
                {"index": 2, "status": "unmet", "evidence": "no compact-separator assertion"},
            ],
        })
        parsed = _parse_review(raw, criteria_count=2)
        self.assertEqual(parsed["decision"], "request_changes")
        self.assertEqual([item["status"] for item in parsed["criteria_assessment"]], ["met", "unmet"])

    def test_every_criterion_answered_met_keeps_the_approval(self):
        raw = json.dumps({
            "decision": "approve", "summary": "Complete.",
            "findings": [],
            "criteria_assessment": [{"index": "1", "status": "MET", "evidence": "line 47"}],
        })
        parsed = _parse_review(raw, criteria_count=1)
        self.assertEqual(parsed["decision"], "approve")
        self.assertEqual(parsed["criteria_assessment"][0]["status"], "met")

    def test_an_approve_with_every_criterion_met_is_never_turned_into_an_error(self):
        # Approve, all criteria met, no findings: nothing about the criteria
        # check may reject this, and the decision must survive as an approval.
        raw = json.dumps({
            "decision": "approve", "summary": "Complete.",
            "findings": [],
            "criteria_assessment": [
                {"index": 1, "status": "met", "evidence": "adds the test"},
                {"index": 2, "status": "met", "evidence": "suite passes"},
            ],
        })
        parsed = _parse_review(raw, criteria_count=2)
        self.assertEqual(parsed["decision"], "approve")
        self.assertEqual(parsed["findings"], [])
        self.assertEqual([item["status"] for item in parsed["criteria_assessment"]], ["met", "met"])

    def test_a_non_string_criterion_is_rejected_before_anything_is_reviewed(self):
        with self.assertRaises(ValueError):
            audit_and_submit_review(
                FakeAPI(login="merge-actor"), FakeAPI(), "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002",
                acceptance_criteria=("a real criterion", 7),
            )

    def test_a_missing_assessment_fails_closed(self):
        raw = json.dumps({"decision": "approve", "summary": "Complete.", "findings": []})
        with self.assertRaises(ValueError):
            _parse_review(raw, criteria_count=1)

    def test_a_partial_assessment_fails_closed(self):
        raw = json.dumps({
            "decision": "approve", "summary": "Complete.", "findings": [],
            "criteria_assessment": [{"index": 1, "status": "met", "evidence": "ok"}],
        })
        with self.assertRaises(ValueError):
            _parse_review(raw, criteria_count=2)

    def test_an_unusable_assessment_fails_closed(self):
        for assessment in (
            [{"index": 0, "status": "met", "evidence": "ok"}],
            [{"index": 1, "status": "maybe", "evidence": "ok"}],
            [{"index": 1, "status": "met", "evidence": ""}],
            [{"index": 1, "status": "met", "evidence": "a"},
             {"index": 1, "status": "met", "evidence": "b"}],
        ):
            raw = json.dumps({
                "decision": "approve", "summary": "Complete.", "findings": [],
                "criteria_assessment": assessment,
            })
            with self.assertRaises(ValueError):
                _parse_review(raw, criteria_count=2)

    def test_the_field_is_ignored_when_no_criteria_were_supplied(self):
        raw = json.dumps({
            "decision": "approve", "summary": "Complete.", "findings": [],
            "criteria_assessment": [{"index": 1, "status": "unmet", "evidence": "irrelevant"}],
        })
        parsed = _parse_review(raw)
        self.assertEqual(parsed["decision"], "approve")
        self.assertEqual(parsed["criteria_assessment"], [])

    def test_the_prompt_numbers_the_criteria_it_supplies(self):
        from openfooty_agents.coordinator.autonomous_auditor import _prompt

        prompt = _prompt(
            {"number": 7, "title": "t", "body": "b"}, [{"filename": "a.py", "patch": "@@ -1 +1 @@\n-a\n+b"}],
            HEAD, acceptance_criteria=("only a.py changes", "the suite passes"),
        )
        payload = _prompt_payload(prompt)
        self.assertEqual(
            payload["acceptance_criteria"],
            [{"index": 1, "criterion": "only a.py changes"},
             {"index": 2, "criterion": "the suite passes"}],
        )
        self.assertIn("criteria_assessment", prompt)

    def test_each_lane_criteria_assessment_reaches_the_body(self):
        read_api = FakeAPI(
            login="merge-actor",
            files=[{"filename": "config/runtime.json", "patch": "@@ -1 +1 @@\n-old\n+new"}],
        )
        reviewer_api = FakeAPI()
        met = {
            "decision": "request_changes", "summary": "First lane.", "findings": [],
            "criteria_assessment": [
                {"index": 1, "status": "met", "evidence": "config updated"},
            ],
        }
        unmet = {
            "decision": "request_changes", "summary": "Second lane.", "findings": [],
            "criteria_assessment": [
                {"index": 1, "status": "unmet", "evidence": "no rollout note"},
            ],
        }
        with patch("openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
                   return_value=("cloudflare", "gemini")), \
             patch("openfooty_agents.coordinator.autonomous_auditor._model_review",
                   side_effect=[("cf-model", met), ("gemini-model", unmet)]):
            result = audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                publisher_logins=("Cyber-Ghorst",),
                acceptance_criteria=("a rollout note exists",),
            )
        body = reviewer_api.calls[0][2]["body"]
        self.assertIn("cloudflare/cf-model:", body)
        self.assertIn("gemini/gemini-model:", body)
        self.assertIn("1. met: a rollout note exists", body)
        self.assertIn("1. unmet: a rollout note exists", body)
        self.assertEqual(result["criteria_unmet"], [1])

    def test_agreeing_lanes_report_the_criteria_once(self):
        read_api = FakeAPI(
            login="merge-actor",
            files=[{"filename": "config/runtime.json", "patch": "@@ -1 +1 @@\n-old\n+new"}],
        )
        reviewer_api = FakeAPI()
        review = {
            "decision": "approve", "summary": "Fine.", "findings": [],
            "criteria_assessment": [
                {"index": 1, "status": "met", "evidence": "config updated"},
            ],
        }
        with patch("openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
                   return_value=("cloudflare", "gemini")), \
             patch("openfooty_agents.coordinator.autonomous_auditor._model_review",
                   side_effect=[("cf-model", review), ("gemini-model", review)]):
            audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                publisher_logins=("Cyber-Ghorst",),
                acceptance_criteria=("a rollout note exists",),
            )
        body = reviewer_api.calls[0][2]["body"]
        self.assertEqual(body.count("1. met: a rollout note exists"), 1)

    def test_the_review_body_records_each_criterion(self):
        read_api = FakeAPI(login="merge-actor")
        reviewer_api = FakeAPI()
        review = {
            "decision": "request_changes", "summary": "Partial.",
            "findings": [],
            "criteria_assessment": [
                {"index": 1, "status": "met", "evidence": "test added"},
                {"index": 2, "status": "unmet", "evidence": "assertion absent"},
            ],
        }
        with patch("openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
                   return_value=("cloudflare",)), \
             patch("openfooty_agents.coordinator.autonomous_auditor._model_review",
                   return_value=("review-model", review)):
            result = audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                publisher_logins=("Cyber-Ghorst",),
                acceptance_criteria=("only a.py changes", "the suite passes"),
            )
        body = reviewer_api.calls[0][2]["body"]
        self.assertIn("Acceptance criteria:", body)
        self.assertIn("2. unmet: the suite passes", body)
        self.assertEqual(reviewer_api.calls[0][2]["event"], "REQUEST_CHANGES")
        self.assertEqual(result["criteria_unmet"], [2])

    def test_criteria_are_bounded(self):
        read_api = FakeAPI(login="merge-actor")
        reviewer_api = FakeAPI()
        with self.assertRaises(ValueError):
            audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002",
                acceptance_criteria="a single string is not a list",
            )
        with self.assertRaises(ValueError):
            audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002",
                acceptance_criteria=tuple("criterion %d" % index for index in range(13)),
            )


class ParallelReviewBatchTests(unittest.TestCase):
    """Diff batches and high-risk lanes may overlap; results stay ordered."""

    @staticmethod
    def _batches(count):
        return [[{"filename": f"src/f{index}.py", "patch": "@@ -1 +1 @@\n-old\n+new"}]
                for index in range(count)]

    def _run(self, *, files, providers, bound, high_risk=False, review_for=None):
        read_api = FakeAPI(login="merge-actor", files=files)
        reviewer_api = FakeAPI()
        clean = {"decision": "approve", "summary": "No defects", "findings": []}
        state = {"now": 0, "peak": 0}
        guard = threading.Lock()

        def slow_review(prompt, provider, **kwargs):
            with guard:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.03)
            with guard:
                state["now"] -= 1
            return review_for(prompt, provider) if review_for else ("review-model", clean)

        with patch("openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
                   return_value=providers), \
             patch("openfooty_agents.coordinator.autonomous_auditor._model_review",
                   side_effect=slow_review) as model, \
             patch("openfooty_agents.coordinator.autonomous_auditor._prompt",
                   side_effect=lambda pr, batch, head, ctx, review_scope, **kwargs:
                       f"prompt-{review_scope['batch']}"):
            result = audit_and_submit_review(
                read_api, reviewer_api, "owner/repo", 7, policy(),
                expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                max_parallel_reviews=bound,
            )
        return result, model, state, reviewer_api

    def test_low_risk_batches_overlap_within_the_bound(self):
        files = [{"filename": f"src/f{index}.py", "patch": "@@ -1 +1 @@\n-old\n+new"}
                 for index in range(3)]
        with patch("openfooty_agents.coordinator.autonomous_auditor._partition_review_files",
                   return_value=self._batches(3)):
            result, model, state, _ = self._run(
                files=files, providers=("gemini",), bound=2,
            )
        self.assertEqual(model.call_count, 3)
        self.assertEqual(state["peak"], 2)
        self.assertEqual(result["status"], "submitted")

    def test_findings_are_aggregated_in_batch_order(self):
        files = [{"filename": f"src/f{index}.py", "patch": "@@ -1 +1 @@\n-old\n+new"}
                 for index in range(3)]

        def review_for(prompt, provider, **kwargs):
            # Later batches answer first, so ordering must not come from timing.
            time.sleep(0.03 * (3 - int(prompt.rsplit("-", 1)[1])))
            return "review-model", {
                "decision": "request_changes", "summary": "issues",
                "findings": [{"severity": "low", "path": prompt, "line": 1, "detail": prompt}],
            }

        with patch("openfooty_agents.coordinator.autonomous_auditor._partition_review_files",
                   return_value=self._batches(3)):
            result, model, _, reviewer_api = self._run(
                files=files, providers=("gemini",), bound=3, review_for=review_for,
            )
        self.assertEqual(model.call_count, 3)
        self.assertEqual(result["finding_count"], 3)
        self.assertEqual(result["decision"], "changes_requested")
        body = reviewer_api.calls[0][2]["body"]
        positions = [body.index(f"- [low] prompt-{index}:1") for index in (1, 2, 3)]
        self.assertEqual(positions, sorted(positions), "findings must keep batch order")

    def test_high_risk_lanes_overlap_within_the_bound(self):
        files = [{"filename": "config/runtime.json", "patch": "@@ -1 +1 @@\n-old\n+new"}]
        result, model, state, _ = self._run(
            files=files, providers=("cloudflare", "gemini"), bound=2,
        )
        self.assertEqual(model.call_count, 2)
        self.assertEqual(state["peak"], 2)
        self.assertEqual(result["providers"], ["cloudflare", "gemini"])

    def test_high_risk_lanes_stay_serial_at_bound_one(self):
        files = [{"filename": "config/runtime.json", "patch": "@@ -1 +1 @@\n-old\n+new"}]
        result, model, state, _ = self._run(
            files=files, providers=("cloudflare", "gemini"), bound=1,
        )
        self.assertEqual(model.call_count, 2)
        self.assertEqual(state["peak"], 1)
        self.assertEqual(result["providers"], ["cloudflare", "gemini"])

    def test_parallel_review_bound_is_validated(self):
        read_api = FakeAPI(login="merge-actor")
        reviewer_api = FakeAPI()
        for bound in (0, 4, True, "2"):
            with self.assertRaises(ValueError):
                audit_and_submit_review(
                    read_api, reviewer_api, "owner/repo", 7, policy(),
                    expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                    max_parallel_reviews=bound,
                )

    def test_a_failing_batch_still_blocks_the_whole_review(self):
        files = [{"filename": f"src/f{index}.py", "patch": "@@ -1 +1 @@\n-old\n+new"}
                 for index in range(2)]
        read_api = FakeAPI(login="merge-actor", files=files)
        reviewer_api = FakeAPI()

        def review(prompt, provider, **kwargs):
            if prompt == "prompt-2":
                raise ProviderError("gemini", FailureKind.QUOTA_EXHAUSTED)
            return "review-model", {"decision": "approve", "summary": "ok", "findings": []}

        with patch("openfooty_agents.coordinator.autonomous_auditor.providers_for_role",
                   return_value=("gemini",)), \
             patch("openfooty_agents.coordinator.autonomous_auditor._model_review",
                   side_effect=review), \
             patch("openfooty_agents.coordinator.autonomous_auditor._partition_review_files",
                   return_value=self._batches(2)), \
             patch("openfooty_agents.coordinator.autonomous_auditor._prompt",
                   side_effect=lambda pr, batch, head, ctx, review_scope, **kwargs:
                       f"prompt-{review_scope['batch']}"):
            with self.assertRaises(ValueError) as raised:
                audit_and_submit_review(
                    read_api, reviewer_api, "owner/repo", 7, policy(),
                    expected_auditor_login="CyGhJa002", executor_login="task-publisher",
                    max_parallel_reviews=2,
                )
        self.assertTrue(str(raised.exception).startswith("auditor_model_unavailable_"))
        self.assertEqual(reviewer_api.calls, [], "a partial review must never be submitted")
