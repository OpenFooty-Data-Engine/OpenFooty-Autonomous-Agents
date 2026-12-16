import os
import unittest
from unittest.mock import patch

from openfooty_agents.providers.completion_route import (
    COMPLETION_RESPONSE_SCHEMA,
    build_grounded_investigator,
)
from openfooty_agents.providers.gemini_model_router import generate_gemini_with_model_fallback
from openfooty_agents.providers.http_adapters import (
    ProviderConfig,
    ProviderError,
    generate,
    generate_with_fallback,
)
from openfooty_agents.providers.routing import FailureKind


class CompletionRouteTests(unittest.TestCase):
    def test_grounding_adds_google_search_tool_and_schema(self):
        cfg = ProviderConfig("gemini", "secret", "gemini-test", zero_cost_confirmed=True)
        with patch.dict(os.environ, {"GEMINI_ZERO_COST_CONFIRMED": "true"}), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"candidates": [{"content": {"parts": [{"text": "{}"}]}}]},
        ) as post:
            generate(
                "gemini", "investigate", config=cfg,
                response_mime_type="application/json",
                response_schema=COMPLETION_RESPONSE_SCHEMA,
                grounding=True,
            )
        payload = post.call_args.args[1]
        self.assertEqual(payload["tools"], [{"google_search": {}}])
        self.assertEqual(payload["generationConfig"]["responseSchema"], COMPLETION_RESPONSE_SCHEMA)

    def test_plain_request_never_contains_a_tools_block(self):
        cfg = ProviderConfig("gemini", "secret", "gemini-test", zero_cost_confirmed=True)
        with patch.dict(os.environ, {"GEMINI_ZERO_COST_CONFIRMED": "true"}), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]},
        ) as post:
            generate("gemini", "hello", config=cfg)
        self.assertNotIn("tools", post.call_args.args[1])

    def test_grounding_is_rejected_for_non_gemini_providers(self):
        cfg = ProviderConfig(
            "cloudflare", "secret", "@cf/model", account_id="account",
            zero_cost_confirmed=True,
        )
        with self.assertRaises(ValueError):
            generate("cloudflare", "hello", config=cfg, grounding=True)

    def test_grounded_fallback_cannot_drop_grounding(self):
        with self.assertRaises(ValueError):
            generate_with_fallback(("cloudflare",), "hello", grounding=True)

    def test_completion_route_calls_the_grounded_gemini_task(self):
        sentinel = object()
        with patch(
            "openfooty_agents.providers.completion_route.generate_gemini_with_model_fallback",
            return_value=sentinel,
        ) as call:
            investigate = build_grounded_investigator(ledger=object())
            self.assertIs(investigate("prompt"), sentinel)
        self.assertEqual(call.call_args.args[0], "completion_investigation")
        self.assertTrue(call.call_args.kwargs["grounding"])
        self.assertEqual(call.call_args.kwargs["response_mime_type"], "application/json")
        self.assertEqual(call.call_args.kwargs["response_schema"], COMPLETION_RESPONSE_SCHEMA)

    def test_live_model_is_never_dispatched_to_generate_content(self):
        with self.assertRaises(ProviderError):
            generate_gemini_with_model_fallback(
                "completion_investigation", "prompt",
                ledger=object(), free_models=("gemini-4-live",),
            )

    def test_live_audio_task_still_requires_the_live_adapter(self):
        with self.assertRaises(ValueError):
            generate_gemini_with_model_fallback(
                "live_audio", "prompt", ledger=object(),
                free_models=("gemini-4-live",),
            )


if __name__ == "__main__":
    unittest.main()


class EvidenceRouteTests(unittest.TestCase):
    def test_primary_route_is_ungrounded_and_uses_the_evidence_schema(self):
        from openfooty_agents.providers.completion_route import (
            EVIDENCE_RESPONSE_SCHEMA,
            build_evidence_investigator,
        )
        from openfooty_agents.providers.http_adapters import ModelResponse

        response = ModelResponse(
            "gemini", "gemini-3.5-flash-lite",
            '{"proposed_value": "Emirates Stadium", "evidence_id": "ev_1", "confidence": 0.9}',
        )
        with patch(
            "openfooty_agents.providers.completion_route.generate_gemini_with_model_fallback",
            return_value=response,
        ) as call:
            investigate = build_evidence_investigator(
                ledger=object(), providers=("gemini",),
            )
            self.assertIs(investigate("prompt"), response)
        self.assertFalse(call.call_args.kwargs["grounding"])
        self.assertEqual(call.call_args.kwargs["response_schema"], EVIDENCE_RESPONSE_SCHEMA)

    def test_cloudflare_is_used_when_gemini_fails(self):
        from openfooty_agents.providers.completion_route import build_evidence_investigator
        from openfooty_agents.providers.http_adapters import ModelResponse

        fallback = ModelResponse(
            "cloudflare", "@cf/model",
            '{"proposed_value": "Emirates Stadium", "evidence_id": "ev_1", "confidence": 0.8}',
        )
        with patch(
            "openfooty_agents.providers.completion_route.generate_gemini_with_model_fallback",
            side_effect=ProviderError("gemini", FailureKind.QUOTA_EXHAUSTED),
        ), patch(
            "openfooty_agents.providers.completion_route.load_provider_config",
            return_value=ProviderConfig(
                "cloudflare", "secret", "@cf/model", account_id="account",
                zero_cost_confirmed=True,
            ),
        ), patch(
            "openfooty_agents.providers.completion_route.generate",
            return_value=fallback,
        ) as generate_call:
            investigate = build_evidence_investigator(
                ledger=object(), providers=("gemini", "cloudflare"),
            )
            self.assertIs(investigate("prompt"), fallback)
        self.assertEqual(generate_call.call_args.args[0], "cloudflare")

    def test_malformed_primary_output_falls_through_to_the_next_free_model(self):
        from openfooty_agents.providers.completion_route import build_evidence_investigator
        from openfooty_agents.providers.http_adapters import ModelResponse

        malformed = ModelResponse("gemini", "gemini-3.5-flash-lite", "not json")
        fallback = ModelResponse(
            "cloudflare", "@cf/model",
            '{"proposed_value": "Emirates Stadium", "evidence_id": "ev_1", "confidence": 0.8}',
        )
        with patch(
            "openfooty_agents.providers.completion_route.generate_gemini_with_model_fallback",
            return_value=malformed,
        ), patch(
            "openfooty_agents.providers.completion_route.load_provider_config",
            return_value=ProviderConfig(
                "cloudflare", "secret", "@cf/model", account_id="account",
                zero_cost_confirmed=True,
            ),
        ), patch(
            "openfooty_agents.providers.completion_route.generate",
            return_value=fallback,
        ):
            investigate = build_evidence_investigator(
                ledger=object(), providers=("gemini", "cloudflare"),
            )
            self.assertIs(investigate("prompt"), fallback)


class FreeOverrideValidationTests(unittest.TestCase):
    def test_rejects_an_override_for_a_disabled_provider(self):
        from openfooty_agents.providers.completion_route import build_evidence_investigator

        with self.assertRaises(ValueError):
            build_evidence_investigator(
                providers=("cloudflare",),
                model_overrides={"gemini": "gemini-3.5-flash-lite"},
            )

    def test_rejects_a_paid_or_live_override(self):
        from openfooty_agents.providers.completion_route import build_evidence_investigator

        for model in ("paid-model", "gemini-4-live"):
            with self.assertRaises(ValueError):
                build_evidence_investigator(
                    providers=("cloudflare",),
                    model_overrides={"cloudflare": model},
                )

    def test_rejects_a_non_free_openrouter_model(self):
        from openfooty_agents.providers.completion_route import build_evidence_investigator

        with self.assertRaises(ValueError):
            build_evidence_investigator(
                providers=("openrouter",),
                model_overrides={"openrouter": "openai/gpt-4o"},
            )

    def test_accepts_a_free_cloudflare_override(self):
        from openfooty_agents.providers.completion_route import build_evidence_investigator

        build_evidence_investigator(
            ledger=object(),
            providers=("cloudflare",),
            model_overrides={"cloudflare": "@cf/meta/llama-3.1-8b-instruct"},
        )


class EvidenceRouteErrorTests(unittest.TestCase):
    def test_a_later_fallback_failure_does_not_hide_gemini_quota(self):
        from openfooty_agents.providers.completion_route import build_evidence_investigator

        config = ProviderConfig(
            "cloudflare", "secret", "@cf/model", account_id="account",
            zero_cost_confirmed=True,
        )
        with patch(
            "openfooty_agents.providers.completion_route.generate_gemini_with_model_fallback",
            side_effect=ProviderError("gemini", FailureKind.QUOTA_EXHAUSTED),
        ), patch(
            "openfooty_agents.providers.completion_route.load_provider_config",
            return_value=config,
        ), patch(
            "openfooty_agents.providers.completion_route.generate",
            side_effect=ProviderError("cloudflare", FailureKind.TRANSIENT),
        ):
            investigate = build_evidence_investigator(
                ledger=object(), providers=("gemini", "cloudflare"),
            )
            with self.assertRaises(ProviderError) as caught:
                investigate("prompt")
        self.assertIs(caught.exception.kind, FailureKind.QUOTA_EXHAUSTED)
