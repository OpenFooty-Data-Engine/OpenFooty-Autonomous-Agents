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
