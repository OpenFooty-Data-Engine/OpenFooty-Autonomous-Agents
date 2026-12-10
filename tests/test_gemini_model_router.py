from datetime import datetime, timezone
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openfooty_agents.providers.gemini_model_router import (
    GitHubQuotaLedger, QuotaLedger, choose_gemini_model, configured_free_models,
    generate_gemini_with_model_fallback, TASK_MODEL_ORDER,
)
from openfooty_agents.providers.http_adapters import ModelResponse, ProviderError
from openfooty_agents.providers.routing import FailureKind


class GeminiModelRouterTests(unittest.TestCase):
    def test_task_selects_best_configured_model(self):
        choice = choose_gemini_model("engineering", {"gemini-3.8-flash", "gemini-3.1-flash-lite"})
        self.assertEqual(choice.model, "gemini-3.8-flash")
        cheap = choose_gemini_model("classification", {"gemini-3.8-flash", "gemini-3.1-flash-lite"})
        self.assertEqual(cheap.model, "gemini-3.1-flash-lite")

    def test_explicitly_selected_model_precedes_task_default(self):
        choice = choose_gemini_model(
            "engineering",
            {"gemini-3.8-flash", "gemini-3.6-flash"},
            preferred_model="gemini-3.6-flash",
        )
        self.assertEqual(choice.model, "gemini-3.6-flash")

    def test_unknown_task_and_empty_allowlist_fail_closed(self):
        with self.assertRaises(ValueError):
            choose_gemini_model("unknown", {"gemini-3.8-flash"})
        with self.assertRaises(ProviderError):
            choose_gemini_model("engineering", set())

    def test_free_allowlist_rejects_unrecognized_model_ids(self):
        configured = configured_free_models({"GEMINI_FREE_MODELS": "gemini-3.8-flash,not-a-model"})
        self.assertEqual(configured, ("gemini-3.8-flash",))

    def test_configured_list_recognizes_gemma4_but_excludes_specialized_ids_from_text_router(self):
        configured = configured_free_models({
            "GEMINI_FREE_MODELS": (
                "gemini-3.8-flash,gemini-3.6-flash,gemma-4-26b-a4b-it,"
                "gemma-4-31b-it,gemini-embedding-2,antigravity-preview-09-2026,"
                "lyria-realtime-exp,gemini-4-hydrogen,gemini-decision-1,gemini-4-live,"
                "gemini-3.8-live,gemini-3.8-live-extended-thinking"
            )
        })
        self.assertIn("gemma-4-26b-a4b-it", configured)
        self.assertIn("gemma-4-31b-it", configured)
        self.assertIn("gemini-4-live", configured)
        self.assertIn("gemini-3.8-live", configured)
        self.assertIn("gemini-3.8-live-extended-thinking", configured)
        for specialized in (
            "gemini-embedding-2", "antigravity-preview-09-2026",
            "lyria-realtime-exp", "gemini-4-hydrogen",
            "gemini-decision-1",
        ):
            self.assertNotIn(specialized, configured)

    def test_code_patch_profile_uses_only_gemini_structured_output_models(self):
        self.assertEqual(
            TASK_MODEL_ORDER["code_patch"],
            ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash", "gemini-2.5-flash-lite"),
        )
        choice = choose_gemini_model(
            "code_patch",
            {"gemini-3.8-flash", "gemini-3.1-flash-lite", "gemma-4-31b-it"},
            preferred_model="gemini-3.8-flash",
        )
        self.assertEqual(choice.model, "gemini-3.8-flash")
        choice = choose_gemini_model(
            "code_patch",
            {"gemini-3.8-flash", "gemini-3.1-flash-lite", "gemma-4-31b-it"},
            ledger=type("Cooldown", (), {"unavailable_until": lambda self, model, now=None: True if model == "gemini-3.8-flash" else None})(),
        )
        self.assertEqual(choice.model, "gemini-3.1-flash-lite")

    def test_code_patch_prefers_gemini_35_then_uses_allowlisted_fallbacks(self):
        order = TASK_MODEL_ORDER["code_patch"]
        self.assertEqual(
            order,
            ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash", "gemini-2.5-flash-lite"),
        )
        preferred = choose_gemini_model(
            "code_patch",
            {"gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite"},
        )
        self.assertEqual(preferred.model, "gemini-3.5-flash-lite")
        fallback = choose_gemini_model(
            "code_patch",
            {"gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite"},
            ledger=type("Cooldown", (), {
                "unavailable_until": lambda self, model, now=None:
                    True if model == "gemini-3.5-flash-lite" else None
            })(),
        )
        self.assertEqual(fallback.model, "gemini-3.1-flash-lite")

    def test_evidence_review_uses_only_schema_capable_gemini_text_models(self):
        order = TASK_MODEL_ORDER["evidence_review"]
        self.assertEqual(
            order,
            (
                "gemini-3.8-flash", "gemini-3.6-flash",
                "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
                "gemini-2.5-flash-lite",
            ),
        )
        self.assertNotIn("gemma-4-31b-it", order)
        self.assertNotIn("gemma-4-26b-a4b-it", order)
        choice = choose_gemini_model(
            "evidence_review",
            {"gemini-3.8-flash", "gemini-3.1-flash-lite"},
            ledger=type("Cooldown", (), {
                "unavailable_until": lambda self, model, now=None:
                    True if model == "gemini-3.8-flash" else None
            })(),
        )
        self.assertEqual(choice.model, "gemini-3.1-flash-lite")

    def test_evidence_review_honours_configured_gemini_35_flash_lite(self):
        choice = choose_gemini_model(
            "evidence_review",
            {
                "gemini-3.8-flash", "gemini-3.6-flash",
                "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
            },
            preferred_model="gemini-3.5-flash-lite",
        )
        self.assertEqual(choice.model, "gemini-3.5-flash-lite")

    def test_gemma4_is_available_as_a_task_specific_fallback(self):
        choice = choose_gemini_model(
            "engineering",
            {"gemini-3.8-flash", "gemma-4-31b-it", "gemma-4-26b-a4b-it"},
        )
        self.assertEqual(choice.model, "gemini-3.8-flash")
        choice = choose_gemini_model(
            "engineering",
            {"gemma-4-31b-it", "gemma-4-26b-a4b-it"},
        )
        self.assertEqual(choice.model, "gemma-4-31b-it")

    def test_daily_quota_cooldown_persists_until_midnight_pacific(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = QuotaLedger(Path(directory) / "quota.json")
            now = datetime(2026, 12, 6, 20, 0, tzinfo=timezone.utc)
            reset = ledger.mark_daily_exhausted("gemini-3.8-flash", now)
            self.assertIsNotNone(ledger.unavailable_until("gemini-3.8-flash", now))
            self.assertIsNone(ledger.unavailable_until("gemini-3.8-flash", reset))

    def test_temporary_quota_cooldown_expires_without_waiting_for_daily_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = QuotaLedger(Path(directory) / "quota.json")
            now = datetime(2026, 12, 6, 20, 0, tzinfo=timezone.utc)
            expiry = ledger.mark_temporarily_unavailable(
                "gemini-3.8-flash", retry_after_seconds=45, now=now,
            )
            self.assertEqual((expiry - now).total_seconds(), 45)
            self.assertIsNone(ledger.unavailable_until("gemini-3.8-flash", expiry))

    def test_temporary_quota_cooldown_is_bounded_to_one_hour(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = QuotaLedger(Path(directory) / "quota.json")
            now = datetime(2026, 12, 6, 20, 0, tzinfo=timezone.utc)
            expiry = ledger.mark_temporarily_unavailable(
                "gemini-3.8-flash", retry_after_seconds=999999, now=now,
            )
            self.assertEqual((expiry - now).total_seconds(), 3600)

    def test_all_allowlisted_models_cooling_down_returns_cooldown_not_daily_quota(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = QuotaLedger(Path(directory) / "quota.json")
            now = datetime(2026, 12, 6, 20, 0, tzinfo=timezone.utc)
            ledger.mark_temporarily_unavailable("gemini-3.8-flash", 45, now)
            ledger.mark_temporarily_unavailable("gemini-3.6-flash", 90, now)
            with self.assertRaises(ProviderError) as caught:
                choose_gemini_model("engineering", {"gemini-3.8-flash", "gemini-3.6-flash"}, ledger, now)
            self.assertEqual(caught.exception.kind, FailureKind.COOLDOWN)
            self.assertEqual(caught.exception.retry_after_seconds, 45)
            self.assertFalse(caught.exception.daily_quota_exhausted)

    def test_no_configured_models_is_configuration_error(self):
        with self.assertRaises(ProviderError) as caught:
            choose_gemini_model("engineering", set())
        self.assertEqual(caught.exception.kind, FailureKind.CONFIGURATION)

    def test_generation_reports_cooldown_after_every_model_has_a_transient_failure(self):
        from unittest.mock import patch
        from openfooty_agents.providers.http_adapters import ProviderConfig
        with tempfile.TemporaryDirectory() as directory:
            ledger = QuotaLedger(Path(directory) / "quota.json")
            config = ProviderConfig("gemini", "test-key", "gemini-3.8-flash", zero_cost_confirmed=True)
            with patch("openfooty_agents.providers.gemini_model_router.load_provider_config", return_value=config), patch(
                "openfooty_agents.providers.gemini_model_router.generate",
                side_effect=[ProviderError("gemini", FailureKind.TRANSIENT), ProviderError("gemini", FailureKind.TRANSIENT)],
            ):
                with self.assertRaises(ProviderError) as caught:
                    generate_gemini_with_model_fallback(
                        "engineering", "prompt", ledger=ledger,
                        free_models=("gemini-3.8-flash", "gemini-3.6-flash"),
                    )
            self.assertEqual(caught.exception.kind, FailureKind.COOLDOWN)
            self.assertGreater(caught.exception.retry_after_seconds, 0)
            self.assertTrue(caught.exception.transient_cooldown)

    def test_router_skips_exhausted_best_model(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = QuotaLedger(Path(directory) / "quota.json")
            now = datetime(2026, 12, 6, 20, 0, tzinfo=timezone.utc)
            ledger.mark_daily_exhausted("gemini-3.8-flash", now)
            choice = choose_gemini_model(
                "engineering",
                {"gemini-3.8-flash", "gemini-3.6-flash"},
                ledger,
                now,
            )
            self.assertEqual(choice.model, "gemini-3.6-flash")

    def test_live_models_are_selected_only_for_live_audio_tasks(self):
        choice = choose_gemini_model(
            "live_audio",
            {"gemini-4-live", "gemini-3.8-live", "gemini-3.8-live-extended-thinking"},
        )
        self.assertEqual(choice.model, "gemini-4-live")

    def test_live_audio_is_not_sent_to_generate_content(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "dedicated Gemini Live API adapter"):
                generate_gemini_with_model_fallback(
                    "live_audio", "prompt", ledger=QuotaLedger(Path(directory) / "quota.json"),
                    free_models=("gemini-3.8-live-extended-thinking",),
                )


    def test_github_quota_ledger_uses_compare_and_swap_and_merges_existing_models(self):
        import base64
        import json
        ledger = GitHubQuotaLedger(token="test-token")
        existing = {"gemini-3.8-flash": "2026-12-07T08:00:00+00:00"}
        encoded = base64.b64encode(json.dumps(existing).encode()).decode()
        with patch.object(
            ledger, "_request",
            side_effect=[
                {"sha": "old-sha", "content": encoded},
                {"content": {"sha": "new-sha"}},
            ],
        ) as request:
            ledger._write({"gemini-3.1-flash-lite": "2026-12-07T09:00:00+00:00"})
        self.assertEqual(request.call_args_list[0].args, ("GET",))
        method, body = request.call_args_list[1].args
        self.assertEqual(method, "PUT")
        self.assertEqual(body["sha"], "old-sha")
        self.assertEqual(body["branch"], "agent-ledger")
        merged = json.loads(base64.b64decode(body["content"]).decode())
        self.assertEqual(set(merged), {"gemini-3.8-flash", "gemini-3.1-flash-lite"})

    def test_model_not_found_404_skips_candidate_and_preserves_transient_cooldown(self):
        from openfooty_agents.providers.http_adapters import ProviderConfig

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"GEMINI_MODEL": "gemini-3.8-flash"}
        ), patch(
            "openfooty_agents.providers.gemini_model_router.load_provider_config",
            return_value=ProviderConfig(
                "gemini", "test-secret", "gemini-3.8-flash",
                zero_cost_confirmed=True,
            ),
        ):
            ledger = QuotaLedger(Path(directory) / "quota.json")
            calls = []

            def fake_generate(provider, prompt, **kwargs):
                model = kwargs["config"].model
                calls.append(model)
                if model == "gemini-3.8-flash":
                    raise ProviderError("gemini", FailureKind.TRANSIENT, 503)
                raise ProviderError("gemini", FailureKind.CONFIGURATION, 404)

            with patch(
                "openfooty_agents.providers.gemini_model_router.generate",
                side_effect=fake_generate,
            ):
                with self.assertRaises(ProviderError) as caught:
                    generate_gemini_with_model_fallback(
                        "evidence_review", "prompt", ledger=ledger,
                        free_models=("gemini-3.8-flash", "gemini-3.6-flash"),
                    )

            cooled = ledger.unavailable_until("gemini-3.8-flash")
            unavailable_404 = ledger.unavailable_until("gemini-3.6-flash")

        self.assertEqual(calls, ["gemini-3.8-flash", "gemini-3.6-flash"])
        self.assertEqual(caught.exception.kind, FailureKind.COOLDOWN)
        self.assertIsNotNone(cooled)
        self.assertIsNone(unavailable_404)

    def test_all_model_not_found_404_fail_as_configuration_not_quota(self):
        from openfooty_agents.providers.http_adapters import ProviderConfig

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"GEMINI_MODEL": "gemini-3.8-flash"}
        ), patch(
            "openfooty_agents.providers.gemini_model_router.load_provider_config",
            return_value=ProviderConfig(
                "gemini", "test-secret", "gemini-3.8-flash",
                zero_cost_confirmed=True,
            ),
        ), patch(
            "openfooty_agents.providers.gemini_model_router.generate",
            side_effect=ProviderError("gemini", FailureKind.CONFIGURATION, 404),
        ):
            with self.assertRaises(ProviderError) as caught:
                generate_gemini_with_model_fallback(
                    "evidence_review", "prompt",
                    ledger=QuotaLedger(Path(directory) / "quota.json"),
                    free_models=("gemini-3.8-flash", "gemini-3.6-flash"),
                )

        self.assertEqual(caught.exception.kind, FailureKind.CONFIGURATION)
        self.assertEqual(caught.exception.status_code, 404)
        self.assertFalse(caught.exception.daily_quota_exhausted)

    def test_generation_falls_back_after_quota_exhaustion(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = QuotaLedger(Path(directory) / "quota.json")
            calls = []
            def fake(provider, prompt, **kwargs):
                calls.append(kwargs["config"].model)
                if len(calls) == 1:
                    raise ProviderError(
                        "gemini", FailureKind.QUOTA_EXHAUSTED, 429,
                        retry_after_seconds=25,
                    )
                return ModelResponse("gemini", kwargs["config"].model, "ok")
            with patch.dict("os.environ", {"GEMINI_MODEL": "gemini-3.6-flash"}), patch(
                "openfooty_agents.providers.gemini_model_router.load_provider_config"
            ) as load, patch(
                "openfooty_agents.providers.gemini_model_router.generate", side_effect=fake
            ):
                from openfooty_agents.providers.http_adapters import ProviderConfig
                load.return_value = ProviderConfig("gemini", "key", "unused", zero_cost_confirmed=True)
                result = generate_gemini_with_model_fallback(
                    "engineering", "prompt", ledger=ledger,
                    free_models=("gemini-3.8-flash", "gemini-3.6-flash"),
                )
            self.assertEqual(result.model, "gemini-3.8-flash")
            self.assertEqual(calls, ["gemini-3.6-flash", "gemini-3.8-flash"])


    def test_transient_failure_cools_selected_model_and_uses_next_code_patch_model(self):
        from openfooty_agents.providers.http_adapters import ProviderConfig

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"GEMINI_MODEL": "gemini-3.1-flash-lite"}
        ), patch(
            "openfooty_agents.providers.gemini_model_router.load_provider_config",
            return_value=ProviderConfig(
                "gemini", "test-secret", "gemini-3.1-flash-lite",
                zero_cost_confirmed=True,
            ),
        ):
            ledger = QuotaLedger(Path(directory) / "quota.json")
            calls = []

            def fake_generate(provider, prompt, **kwargs):
                model = kwargs["config"].model
                calls.append(model)
                if model == "gemini-3.1-flash-lite":
                    raise ProviderError(
                        "gemini", FailureKind.TRANSIENT, 503,
                    )
                return ModelResponse("gemini", model, '{"summary":"ok"}')

            with patch(
                "openfooty_agents.providers.gemini_model_router.generate",
                side_effect=fake_generate,
            ):
                result = generate_gemini_with_model_fallback(
                    "code_patch",
                    "private prompt",
                    ledger=ledger,
                    free_models=("gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-2.5-flash-lite"),
                    response_mime_type="application/json",
                    response_schema={"type": "OBJECT"},
                )
            cooldown = ledger.unavailable_until("gemini-3.1-flash-lite")

        self.assertEqual(calls, ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"])
        self.assertEqual(result.model, "gemini-3.5-flash-lite")
        self.assertIsNotNone(cooldown)

    def test_gemini_model_failure_logs_safe_structured_output_diagnostics(self):
        import json
        from openfooty_agents.providers.http_adapters import ProviderConfig

        schema = {
            "type": "OBJECT",
            "properties": {"summary": {"type": "STRING"}},
            "required": ["summary"],
        }
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            "os.environ",
            {
                "GEMINI_MODEL": "gemini-3.1-flash-lite",
                "GEMINI_ZERO_COST_CONFIRMED": "true",
            },
        ), patch(
            "openfooty_agents.providers.gemini_model_router.load_provider_config",
            return_value=ProviderConfig(
                "gemini", "test-secret", "gemini-3.1-flash-lite",
                zero_cost_confirmed=True,
            ),
        ), patch(
            "openfooty_agents.providers.gemini_model_router.generate",
            side_effect=ProviderError(
                "gemini", FailureKind.INVALID_OUTPUT, 400,
            ),
        ):
            with self.assertLogs(
                "openfooty_agents.providers.gemini_model_router", level="INFO"
            ) as captured:
                with self.assertRaises(ProviderError):
                    generate_gemini_with_model_fallback(
                        "code_patch",
                        "private prompt that must not be logged",
                        ledger=QuotaLedger(Path(directory) / "quota.json"),
                        free_models=("gemini-3.1-flash-lite",),
                        response_mime_type="application/json",
                        response_schema=schema,
                    )

        diagnostic_lines = [
            line for line in captured.output
            if "OPENFOOTY_GEMINI_MODEL_DIAGNOSTIC " in line
        ]
        self.assertEqual(len(diagnostic_lines), 1)
        event = json.loads(
            diagnostic_lines[0].split(
                "OPENFOOTY_GEMINI_MODEL_DIAGNOSTIC ", 1
            )[1]
        )
        self.assertEqual(event["provider"], "gemini")
        self.assertEqual(event["model"], "gemini-3.1-flash-lite")
        self.assertEqual(event["task_profile"], "code_patch")
        self.assertEqual(event["failure_kind"], "invalid_output")
        self.assertEqual(event["status_code"], 400)
        self.assertTrue(event["json_mode"])
        self.assertTrue(event["schema_requested"])
        combined = "\\n".join(captured.output)
        self.assertNotIn("private prompt", combined)
        self.assertNotIn("test-secret", combined)
        self.assertNotIn("responseSchema", combined)

if __name__ == "__main__":
    unittest.main()
