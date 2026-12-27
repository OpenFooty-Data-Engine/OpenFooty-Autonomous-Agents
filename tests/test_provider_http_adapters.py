from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from openfooty_agents.providers.http_adapters import (
    DEFAULT_ENDPOINTS,
    ModelResponse,
    ProviderConfig,
    ProviderError,
    NVIDIA_NO_THINKING,
    _extract_text,
    generate,
    generate_with_fallback,
    load_provider_config,
)
from openfooty_agents.providers.routing import FailureKind


class ProviderAdapterTests(unittest.TestCase):
    def test_config_requires_key_model_and_cloudflare_account(self):
        with self.assertRaises(ProviderError):
            load_provider_config("runcrate", {})
        with self.assertRaises(ProviderError):
            load_provider_config("cloudflare", {
                "CLOUDFLARE_API_TOKEN": "secret",
                "CLOUDFLARE_MODEL": "@cf/model",
                "CLOUDFLARE_ZERO_COST_CONFIRMED": "true",
            })
        with self.assertRaises(ProviderError):
            load_provider_config("runcrate", {
                "RUNCRATE_API_KEY": "secret",
                "RUNCRATE_MODEL": "free-model",
                "RUNCRATE_ZERO_COST_CONFIRMED": "true",
            })

    def test_provider_requires_explicit_zero_cost_confirmation(self):
        with self.assertRaises(ProviderError):
            load_provider_config("runcrate", {
                "RUNCRATE_API_KEY": "secret",
                "RUNCRATE_MODEL": "model",
                "RUNCRATE_FREE_MODELS": "model",
            })
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ProviderError):
                generate(
                    "nvidia", "prompt",
                    config=ProviderConfig(
                        "nvidia", "secret", "model",
                        base_url="https://example.test/v1", zero_cost_confirmed=True,
                    ),
                )

    def test_unverified_zai_is_disabled_even_with_credentials(self):
        with self.assertRaises(ProviderError):
            load_provider_config("zai", {
                "ZAI_API_KEY": "secret",
                "ZAI_MODEL": "model",
            })

    def test_kilo_anonymous_free_model_request_is_pinned_and_has_no_auth_header(self):
        values = {
            "KILO_FREE_ZERO_COST_CONFIRMED": "true",
            "KILO_FREE_DATA_POLICY_CONFIRMED": "true",
        }
        cfg = load_provider_config("kilo", values)
        self.assertEqual(cfg.api_key, "")
        self.assertEqual(cfg.model, "recursive/flint-v1.1:free")
        self.assertEqual(cfg.base_url, "https://ai-gateway.kilo.ai/api/v1")
        schema = {"type": "OBJECT", "properties": {"ok": {"type": "BOOLEAN"}}}
        with patch.dict(os.environ, values, clear=True), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"choices": [{"message": {"content": '{"ok":true}'}}]},
        ) as post:
            result = generate(
                "kilo", "Return JSON for this synthetic test only", config=cfg,
                response_mime_type="application/json", response_schema=schema,
            )
        self.assertEqual(result.provider, "kilo")
        self.assertTrue(result.json_mode)
        # Flint advertises JSON mode, not JSON-schema enforcement.
        self.assertFalse(result.schema_passed)
        self.assertEqual(post.call_args.args[0], "https://ai-gateway.kilo.ai/api/v1/chat/completions")
        self.assertEqual(post.call_args.args[1]["model"], "recursive/flint-v1.1:free")
        self.assertEqual(post.call_args.args[1]["response_format"], {"type": "json_object"})
        self.assertNotIn("Authorization", post.call_args.args[2])

    def test_kilo_rejects_manual_endpoint_or_credential_override(self):
        values = {
            "KILO_FREE_ZERO_COST_CONFIRMED": "true",
            "KILO_FREE_DATA_POLICY_CONFIRMED": "true",
        }
        with patch.dict(os.environ, values, clear=True):
            for cfg in (
                ProviderConfig("kilo", "", "recursive/flint-v1.1:free",
                               base_url="https://attacker.invalid/api/v1", zero_cost_confirmed=True),
                ProviderConfig("kilo", "unexpected-key", "recursive/flint-v1.1:free",
                               base_url="https://ai-gateway.kilo.ai/api/v1", zero_cost_confirmed=True),
            ):
                with self.subTest(config=cfg), self.assertRaises(ProviderError):
                    generate("kilo", "synthetic", config=cfg)

    def test_kilo_429_is_terminal_quota_exhaustion_for_the_attempt(self):
        from io import BytesIO
        from urllib.error import HTTPError
        cfg = ProviderConfig(
            "kilo", "", "recursive/flint-v1.1:free",
            base_url="https://ai-gateway.kilo.ai/api/v1", zero_cost_confirmed=True,
        )
        error = HTTPError("https://ai-gateway.kilo.ai/", 429, "limited", {}, BytesIO(b"{}"))
        with patch.dict(os.environ, {
            "KILO_FREE_ZERO_COST_CONFIRMED": "true",
            "KILO_FREE_DATA_POLICY_CONFIRMED": "true",
        }, clear=True), patch(
            "openfooty_agents.providers.http_adapters.urlopen", side_effect=error,
        ):
            with self.assertRaises(ProviderError) as caught:
                generate("kilo", "synthetic", config=cfg)
        self.assertEqual(caught.exception.kind, FailureKind.QUOTA_EXHAUSTED)
        self.assertEqual(caught.exception.status_code, 429)

    def test_kilo_requires_both_cost_and_data_policy_attestations(self):
        with self.assertRaises(ProviderError):
            load_provider_config("kilo", {
                "KILO_FREE_ZERO_COST_CONFIRMED": "true",
            })
        with self.assertRaises(ProviderError):
            load_provider_config("kilo", {
                "KILO_FREE_DATA_POLICY_CONFIRMED": "true",
            })

    def test_kilo_rejects_dynamic_auto_router_and_non_allowlisted_models(self):
        base = {
            "KILO_FREE_ZERO_COST_CONFIRMED": "true",
            "KILO_FREE_DATA_POLICY_CONFIRMED": "true",
        }
        for model in ("kilo-auto/free", "meta/muse-ember-1.1:free", "nvidia/nemotron-3-ultra-550b-a55b:free"):
            with self.subTest(model=model), self.assertRaises(ProviderError):
                load_provider_config("kilo", {**base, "KILO_FREE_MODEL": model})

    def test_gemini_request_shape_and_response(self):
        cfg = ProviderConfig("gemini", "secret", "gemini-test", zero_cost_confirmed=True)
        schema = {
            "type": "OBJECT",
            "properties": {"summary": {"type": "STRING"}},
            "required": ["summary"],
        }
        with patch.dict(os.environ, {"GEMINI_ZERO_COST_CONFIRMED": "true"}), patch("openfooty_agents.providers.http_adapters._post", return_value={
            "candidates": [{"content": {"parts": [{"text": "Hello"}]}}]
        }) as post:
            result = generate(
                "gemini", "Say hello", config=cfg,
                response_mime_type="application/json", response_schema=schema,
            )
        self.assertEqual(result.text, "Hello")
        self.assertTrue(result.json_mode)
        self.assertTrue(result.schema_passed)
        self.assertEqual(result.candidate_count, 1)
        self.assertEqual(result.text_part_count, 1)
        self.assertEqual(result.thought_part_count, 0)
        args = post.call_args.args
        self.assertIn("generateContent", args[0])
        self.assertNotIn("secret", args[0])
        self.assertEqual(args[2]["x-goog-api-key"], "secret")
        self.assertEqual(args[1]["contents"][0]["parts"][0]["text"], "Say hello")
        self.assertEqual(args[1]["generationConfig"]["responseMimeType"], "application/json")
        self.assertEqual(args[1]["generationConfig"]["responseSchema"], schema)

    def test_gemini_json_extraction_ignores_thought_parts(self):
        payload = {
            "candidates": [{
                "finishReason": "STOP",
                "content": {
                    "parts": [
                        {"text": "I should inspect the requested change first.", "thought": True},
                        {"text": '{"summary":"Add deterministic test","patch":"diff --git ...","tests":["JSON round trip"]}'},
                    ]
                }
            }]
        }
        result = _extract_text("gemini", "gemini-3.8-flash", payload)
        self.assertEqual(result.finish_reason, "STOP")
        self.assertEqual(result.candidate_count, 1)
        self.assertEqual(result.text_part_count, 1)
        self.assertEqual(result.thought_part_count, 1)
        self.assertEqual(
            json.loads(result.text),
            {
                "summary": "Add deterministic test",
                "patch": "diff --git ...",
                "tests": ["JSON round trip"],
            },
        )

    def test_gemini_response_with_only_thought_text_is_invalid(self):
        payload = {
            "candidates": [{
                "content": {
                    "parts": [{"text": "Internal reasoning only", "thought": True}]
                }
            }]
        }
        with self.assertRaises(ProviderError) as caught:
            _extract_text("gemini", "gemini-3.8-flash", payload)
        self.assertEqual(caught.exception.kind, FailureKind.INVALID_OUTPUT)

    def test_cloudflare_request_shape(self):
        cfg = ProviderConfig("cloudflare", "secret", "@cf/model", account_id="account", zero_cost_confirmed=True)
        with patch.dict(os.environ, {"CLOUDFLARE_ZERO_COST_CONFIRMED": "true"}), patch("openfooty_agents.providers.http_adapters._post", return_value={
            "result": {"response": "Hello"}
        }) as post:
            result = generate("cloudflare", "Say hello", config=cfg)
        self.assertEqual(result.text, "Hello")
        self.assertIn("/accounts/account/ai/run/", post.call_args.args[0])
        self.assertEqual(post.call_args.args[2]["Authorization"], "Bearer secret")
        self.assertEqual(post.call_args.args[1]["messages"][0]["content"], "Say hello")

    def test_cloudflare_json_schema_request_shape_and_diagnostics(self):
        cfg = ProviderConfig("cloudflare", "secret", "@cf/zai-org/glm-4.7-flash", account_id="account", zero_cost_confirmed=True)
        schema = {
            "type": "OBJECT",
            "properties": {
                "summary": {"type": "STRING"},
                "tests": {"type": "ARRAY", "items": {"type": "STRING"}},
            },
            "required": ["summary", "tests"],
        }
        response_text = '{"summary":"Safe proposal","tests":["round trip"]}'
        with patch.dict(os.environ, {"CLOUDFLARE_ZERO_COST_CONFIRMED": "true"}), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"result": {"choices": [{"message": {"content": response_text}}]}},
        ) as post:
            result = generate(
                "cloudflare", "Return a JSON object", config=cfg,
                response_mime_type="application/json", response_schema=schema,
            )
        self.assertEqual(result.text, response_text)
        self.assertTrue(result.json_mode)
        self.assertTrue(result.schema_passed)
        self.assertEqual(
            post.call_args.args[1]["response_format"],
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "openfooty_code_patch_proposal",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "summary": {"type": "string"},
                            "tests": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["summary", "tests"],
                    },
                    "strict": True,
                },
            },
        )

    def test_cloudflare_json_mode_without_schema_requests_json_object(self):
        cfg = ProviderConfig("cloudflare", "secret", "@cf/model", account_id="account", zero_cost_confirmed=True)
        with patch.dict(os.environ, {"CLOUDFLARE_ZERO_COST_CONFIRMED": "true"}), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"result": {"response": '{"ok":true}'}},
        ) as post:
            result = generate(
                "cloudflare", "Return JSON", config=cfg,
                response_mime_type="application/json",
            )
        self.assertTrue(result.json_mode)
        self.assertFalse(result.schema_passed)
        self.assertEqual(
            post.call_args.args[1]["response_format"],
            {"type": "json_object"},
        )

    def test_cloudflare_glm_disables_reasoning_for_bounded_text_calls(self):
        cfg = ProviderConfig("cloudflare", "secret", "@cf/zai-org/glm-4.7-flash", account_id="account", zero_cost_confirmed=True)
        with patch.dict(os.environ, {"CLOUDFLARE_ZERO_COST_CONFIRMED": "true"}), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"result": {"choices": [{"message": {"content": "Hello"}}]}},
        ) as post:
            generate("cloudflare", "Say hello", config=cfg, max_tokens=64)
        self.assertEqual(
            post.call_args.args[1]["chat_template_kwargs"],
            {"enable_thinking": False},
        )

    def test_cloudflare_glm_chat_completion_response_shape(self):
        # GLM-4.7 Flash documents a chat-completions output under the
        # Workers AI REST response's result field.
        cfg = ProviderConfig("cloudflare", "secret", "@cf/zai-org/glm-4.7-flash", account_id="account", zero_cost_confirmed=True)
        payload = {
            "success": True,
            "result": {
                "id": "completion-id",
                "object": "chat.completion",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "OPENFOOTY_PROVIDER_SMOKE_OK"},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 8, "completion_tokens": 4},
            },
            "errors": [],
            "messages": [],
        }
        with patch.dict(os.environ, {"CLOUDFLARE_ZERO_COST_CONFIRMED": "true"}), patch(
            "openfooty_agents.providers.http_adapters._post", return_value=payload
        ):
            result = generate("cloudflare", "Say hello", config=cfg)
        self.assertEqual(result.text, "OPENFOOTY_PROVIDER_SMOKE_OK")

    def test_cloudflare_legacy_response_shape_remains_supported(self):
        result = _extract_text(
            "cloudflare", "@cf/meta/llama-3.1-8b-instruct",
            {"result": {"response": "Legacy response"}},
        )
        self.assertEqual(result.text, "Legacy response")

    def test_cloudflare_unwrapped_chat_completion_is_supported(self):
        result = _extract_text(
            "cloudflare", "@cf/zai-org/glm-4.7-flash",
            {"choices": [{"message": {"content": "Unwrapped response"}}]},
        )
        self.assertEqual(result.text, "Unwrapped response")

    def test_cooldown_ledger_skips_a_cooling_provider(self):
        class Ledger:
            def unavailable_until(self, provider):
                return object() if provider == "nvidia" else None

            def clear(self, provider):
                pass

            def defer(self, provider, seconds):
                pass

        with patch.dict(os.environ, {
            "NVIDIA_API_KEY": "secret",
            "NVIDIA_MODEL": "model",
            "NVIDIA_FREE_MODELS": "model",
            "NVIDIA_ZERO_COST_CONFIRMED": "true",
            "NVIDIA_FREE_DATA_POLICY_CONFIRMED": "true",
            "KILO_FREE_ZERO_COST_CONFIRMED": "true",
            "KILO_FREE_DATA_POLICY_CONFIRMED": "true",
        }), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"choices": [{"message": {"content": "Hello"}}]},
        ) as post:
            result = generate_with_fallback(
                ("nvidia", "kilo"), "Say hello", cooldown_ledger=Ledger(),
            )
        self.assertEqual(result.text, "Hello")
        self.assertEqual(
            post.call_args.args[0],
            DEFAULT_ENDPOINTS["kilo"] + "/chat/completions",
        )

    def test_quota_failure_records_a_cooldown(self):
        class Ledger:
            def __init__(self):
                self.deferred = []

            def unavailable_until(self, provider):
                return None

            def clear(self, provider):
                pass

            def defer(self, provider, seconds):
                self.deferred.append((provider, seconds))

        ledger = Ledger()
        with patch.dict(os.environ, {
            "NVIDIA_API_KEY": "secret",
            "NVIDIA_MODEL": "model",
            "NVIDIA_FREE_MODELS": "model",
            "NVIDIA_ZERO_COST_CONFIRMED": "true",
            "NVIDIA_FREE_DATA_POLICY_CONFIRMED": "true",
        }), patch(
            "openfooty_agents.providers.http_adapters._post",
            side_effect=ProviderError(
                "provider", FailureKind.QUOTA_EXHAUSTED, 429,
                retry_after_seconds=120,
            ),
        ):
            with self.assertRaises(ProviderError):
                generate_with_fallback(("nvidia",), "hi", cooldown_ledger=ledger)
        self.assertEqual(ledger.deferred, [("nvidia", 120)])

    def test_usage_snapshot_counts_successful_calls(self):
        from openfooty_agents.providers.http_adapters import (
            provider_usage_snapshot, reset_provider_usage,
        )

        reset_provider_usage()
        self.addCleanup(reset_provider_usage)
        with patch.dict(os.environ, {
            "NVIDIA_API_KEY": "secret",
            "NVIDIA_MODEL": "model",
            "NVIDIA_FREE_MODELS": "model",
            "NVIDIA_ZERO_COST_CONFIRMED": "true",
            "NVIDIA_FREE_DATA_POLICY_CONFIRMED": "true",
        }), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"choices": [{"message": {"content": "Hello"}}]},
        ):
            generate_with_fallback(("nvidia",), "hi")
        self.assertEqual(provider_usage_snapshot(), {"nvidia": {"success": 1}})

    def test_openai_compatible_request_shape(self):
        cfg = ProviderConfig(
            "nvidia", "secret", "model",
            base_url=DEFAULT_ENDPOINTS["nvidia"], zero_cost_confirmed=True,
        )
        with patch.dict(os.environ, {
            "NVIDIA_FREE_MODELS": "model",
            "NVIDIA_ZERO_COST_CONFIRMED": "true",
            "NVIDIA_FREE_DATA_POLICY_CONFIRMED": "true",
        }), patch("openfooty_agents.providers.http_adapters._post", return_value={
            "choices": [{"message": {"content": "Hello"}}]
        }) as post:
            result = generate("nvidia", "Say hello", config=cfg)
        self.assertEqual(result.text, "Hello")
        self.assertEqual(
            post.call_args.args[0],
            DEFAULT_ENDPOINTS["nvidia"] + "/chat/completions",
        )

    def test_nvidia_rejects_a_redirected_base_url(self):
        # A free NVIDIA key must not be pointed at another gateway through a
        # *_BASE_URL override.
        cfg = ProviderConfig(
            "nvidia", "secret", "model",
            base_url="https://example.test/v1", zero_cost_confirmed=True,
        )
        with patch.dict(os.environ, {
            "NVIDIA_FREE_MODELS": "model",
            "NVIDIA_ZERO_COST_CONFIRMED": "true",
            "NVIDIA_FREE_DATA_POLICY_CONFIRMED": "true",
        }), patch("openfooty_agents.providers.http_adapters._post"):
            with self.assertRaises(ProviderError):
                generate("nvidia", "Say hello", config=cfg)

    def test_nvidia_sends_the_schema_as_standard_json_schema(self):
        # NIM rejects a Gemini-style uppercase schema ("Failed to compile json
        # grammar"), so the request carries lowercase JSON Schema types.
        cfg = ProviderConfig(
            "nvidia", "secret", "nvidia/model",
            base_url=DEFAULT_ENDPOINTS["nvidia"], zero_cost_confirmed=True,
        )
        schema = {
            "type": "OBJECT",
            "properties": {"decision": {"type": "STRING"}},
            "required": ["decision"],
        }
        with patch.dict(os.environ, {
            "NVIDIA_FREE_MODELS": "nvidia/model",
            "NVIDIA_ZERO_COST_CONFIRMED": "true",
            "NVIDIA_FREE_DATA_POLICY_CONFIRMED": "true",
        }), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"choices": [{"message": {"content": '{"decision": "approve"}'}}]},
        ) as post:
            result = generate(
                "nvidia", "Review", config=cfg,
                max_tokens=256, response_mime_type="application/json",
                response_schema=schema,
            )
        payload = post.call_args.args[1]
        self.assertEqual(payload["response_format"]["type"], "json_schema")
        self.assertEqual(
            payload["response_format"]["json_schema"]["schema"]["type"], "object",
        )
        self.assertTrue(payload["response_format"]["json_schema"]["strict"])
        # Reasoning models need room for the answer after their reasoning.
        self.assertGreaterEqual(payload["max_tokens"], 4096)
        # A 9.5k-character review prompt spent the whole budget on reasoning and
        # returned empty content, so JSON calls ask for the answer only.
        # Pin the wire value, then tie it to the constant the roster names, so
        # neither side can drift without a failure.
        self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(payload["chat_template_kwargs"], NVIDIA_NO_THINKING["chat_template_kwargs"])
        self.assertTrue(result.json_mode)
        self.assertTrue(result.schema_passed)

    def test_nvidia_leaves_reasoning_on_for_a_plain_text_reply(self):
        cfg = ProviderConfig(
            "nvidia", "secret", "nvidia/model",
            base_url=DEFAULT_ENDPOINTS["nvidia"], zero_cost_confirmed=True,
        )
        with patch.dict(os.environ, {
            "NVIDIA_FREE_MODELS": "nvidia/model",
            "NVIDIA_ZERO_COST_CONFIRMED": "true",
            "NVIDIA_FREE_DATA_POLICY_CONFIRMED": "true",
        }), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"choices": [{"message": {"content": "Hello"}}]},
        ) as post:
            generate("nvidia", "Say hello", config=cfg)
        payload = post.call_args.args[1]
        # Plain text keeps reasoning on: the switch is scoped to JSON calls.
        self.assertNotIn("chat_template_kwargs", payload)
        self.assertNotIn("response_format", payload)

    def test_openrouter_pins_the_free_model_and_blocks_gateway_fallbacks(self):
        cfg = ProviderConfig(
            "openrouter", "secret", "meta/muse-ember-1.1:free",
            base_url="https://openrouter.ai/api/v1", zero_cost_confirmed=True,
        )
        with patch.dict(os.environ, {
            "OPENROUTER_ZERO_COST_CONFIRMED": "true",
            "OPENROUTER_FREE_MODELS": "meta/muse-ember-1.1:free",
        }), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"choices": [{"message": {"content": "Hello"}}]},
        ) as post:
            result = generate("openrouter", "Say hello", config=cfg)
        self.assertEqual(result.text, "Hello")
        payload = post.call_args.args[1]
        self.assertEqual(payload["model"], "meta/muse-ember-1.1:free")
        self.assertEqual(payload["provider"], {"allow_fallbacks": False})
        self.assertEqual(payload["max_tokens"], 2048)
        self.assertEqual(payload["reasoning"], {"effort": "minimal"})
        self.assertEqual(post.call_args.args[2]["Authorization"], "Bearer secret")

    def test_openrouter_http_200_top_level_error_is_classified(self):
        with self.assertRaises(ProviderError) as caught:
            _extract_text("openrouter", "model", {
                "error": {"code": 404, "message": "model not found"}
            })
        self.assertEqual(caught.exception.kind, FailureKind.CONFIGURATION)
        self.assertEqual(caught.exception.status_code, 404)

    def test_openrouter_per_choice_error_is_classified(self):
        with self.assertRaises(ProviderError) as caught:
            _extract_text("openrouter", "model", {
                "choices": [{"error": {"code": 503, "message": "temporarily unavailable"}}]
            })
        self.assertEqual(caught.exception.kind, FailureKind.TRANSIENT)
        self.assertEqual(caught.exception.status_code, 503)

    def test_openrouter_accepts_text_content_parts(self):
        result = _extract_text("openrouter", "model", {
            "choices": [{"message": {"content": [
                {"type": "text", "text": "OPENFOOTY_"},
                {"type": "text", "text": "OK"},
                {"type": "image_url", "image_url": {"url": "ignored"}},
            ]}}]
        })
        self.assertEqual(result.text, "OPENFOOTY_OK")

    def test_openrouter_missing_choices_reports_only_safe_shape_metadata(self):
        with self.assertRaises(ProviderError) as caught:
            _extract_text("openrouter", "model", {
                "id": "redacted", "data": {"payload": "not logged"}, "choices": None,
            })
        self.assertEqual(caught.exception.kind, FailureKind.INVALID_OUTPUT)
        self.assertEqual(caught.exception.response_shape["top_level_keys"], ["choices", "data", "id"])
        self.assertEqual(caught.exception.response_shape["data_keys"], ["payload"])

    def test_openrouter_missing_choices_remains_invalid_output(self):
        with self.assertRaises(ProviderError) as caught:
            _extract_text("openrouter", "model", {"id": "response-without-choices"})
        self.assertEqual(caught.exception.kind, FailureKind.INVALID_OUTPUT)

    def test_openrouter_json_schema_request_shape(self):
        cfg = ProviderConfig(
            "openrouter", "secret", "meta/muse-ember-1.1:free",
            base_url="https://openrouter.ai/api/v1", zero_cost_confirmed=True,
        )
        schema = {"type": "object", "properties": {"summary": {"type": "string"}}}
        with patch.dict(os.environ, {
            "OPENROUTER_ZERO_COST_CONFIRMED": "true",
            "OPENROUTER_FREE_MODELS": "meta/muse-ember-1.1:free",
        }), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"choices": [{"message": {"content": '{"summary":"ok"}'}}]},
        ) as post:
            result = generate(
                "openrouter", "Return JSON", config=cfg,
                response_mime_type="application/json", response_schema=schema,
            )
        self.assertTrue(result.json_mode)
        payload = post.call_args.args[1]
        self.assertEqual(payload["response_format"]["type"], "json_schema")
        self.assertTrue(payload["response_format"]["json_schema"]["strict"])

    def test_nvidia_config_requires_free_data_policy_attestation(self):
        values = {
            "NVIDIA_API_KEY": "secret",
            "NVIDIA_MODEL": "nemotron",
            "NVIDIA_FREE_MODELS": "nemotron",
            "NVIDIA_ZERO_COST_CONFIRMED": "true",
        }
        with self.assertRaises(ProviderError):
            load_provider_config("nvidia", values)

    def test_nvidia_config_loads_with_all_attestations_and_default_endpoint(self):
        cfg = load_provider_config("nvidia", {
            "NVIDIA_API_KEY": "secret",
            "NVIDIA_MODEL": "nemotron",
            "NVIDIA_FREE_MODELS": "nemotron",
            "NVIDIA_ZERO_COST_CONFIRMED": "true",
            "NVIDIA_FREE_DATA_POLICY_CONFIRMED": "true",
        })
        self.assertEqual(cfg.model, "nemotron")
        self.assertEqual(cfg.base_url, "https://integrate.api.nvidia.com/v1")
        self.assertTrue(cfg.zero_cost_confirmed)

    def test_groq_is_no_longer_a_supported_provider(self):
        with self.assertRaises(ProviderError):
            load_provider_config("groq", {
                "GROQ_API_KEY": "secret",
                "GROQ_MODEL": "free-model",
                "GROQ_ZERO_COST_CONFIRMED": "true",
            })

    def test_free_gateways_require_an_allowlisted_model_and_pin_the_endpoint(self):
        runcrate = load_provider_config("runcrate", {
            "RUNCRATE_API_KEY": "secret",
            "RUNCRATE_ZERO_COST_CONFIRMED": "true",
            "RUNCRATE_FREE_MODELS": "zai-org/GLM-5.3-Flash, openai/gpt-oss-120b",
            "RUNCRATE_BASE_URL": "https://paid.example/v1",
        })
        self.assertEqual(runcrate.model, "zai-org/GLM-5.3-Flash")
        self.assertEqual(runcrate.base_url, "https://api.runcrate.ai/v1")

        with self.assertRaises(ProviderError):
            load_provider_config("runcrate", {
                "RUNCRATE_API_KEY": "secret",
                "RUNCRATE_ZERO_COST_CONFIRMED": "true",
                "RUNCRATE_FREE_MODELS": "zai-org/GLM-5.3-Flash",
                "RUNCRATE_MODEL": "zai-org/GLM-5.3-Paid",
            })

        with self.assertRaises(ProviderError):
            load_provider_config("openrouter", {
                "OPENROUTER_API_KEY": "secret",
                "OPENROUTER_ZERO_COST_CONFIRMED": "true",
                "OPENROUTER_FREE_MODELS": "openai/gpt-oss-20b",
            })

        openrouter = load_provider_config("openrouter", {
            "OPENROUTER_API_KEY": "secret",
            "OPENROUTER_ZERO_COST_CONFIRMED": "true",
            "OPENROUTER_FREE_MODELS": "meta/muse-ember-1.1:free",
        })
        self.assertEqual(openrouter.model, "meta/muse-ember-1.1:free")
        self.assertEqual(openrouter.base_url, "https://openrouter.ai/api/v1")

        ai_gateway = load_provider_config("ai_gateway", {
            "AI_GATEWAY_BASE_URL": "http://127.0.0.1:4000/v1",
            "AI_GATEWAY_ZERO_COST_CONFIRMED": "true",
            "AI_GATEWAY_FREE_MODELS": "openai/gpt-oss-120b",
        })
        self.assertEqual(ai_gateway.model, "openai/gpt-oss-120b")
        self.assertEqual(ai_gateway.base_url, "http://127.0.0.1:4000/v1")
        self.assertEqual(ai_gateway.api_key, "")

    def test_ai_gateway_is_keyless_and_sends_no_authorization_header(self):
        with patch.dict(os.environ, {
            "AI_GATEWAY_BASE_URL": "http://127.0.0.1:4000/v1",
            "AI_GATEWAY_ZERO_COST_CONFIRMED": "true",
            "AI_GATEWAY_FREE_MODELS": "openai/gpt-oss-120b",
        }, clear=True), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"choices": [{"message": {"content": "OK"}}]},
        ) as post:
            result = generate("ai_gateway", "Say OK")
        self.assertEqual(result.text, "OK")
        self.assertEqual(post.call_args.args[0], "http://127.0.0.1:4000/v1/chat/completions")
        self.assertNotIn("Authorization", post.call_args.args[2])

    def test_free_gateway_call_boundary_rejects_a_paid_endpoint_override(self):
        with patch.dict(os.environ, {
            "RUNCRATE_API_KEY": "secret",
            "RUNCRATE_ZERO_COST_CONFIRMED": "true",
            "RUNCRATE_FREE_MODELS": "zai-org/GLM-5.3-Flash",
        }, clear=True):
            with self.assertRaises(ProviderError):
                generate("runcrate", "prompt", config=ProviderConfig(
                    "runcrate", "secret", "zai-org/GLM-5.3-Flash",
                    base_url="https://paid.example/v1", zero_cost_confirmed=True,
                ))
            with patch("openfooty_agents.providers.http_adapters._post", return_value={
                "choices": [{"message": {"content": "Hello"}}]
            }) as post:
                result = generate("runcrate", "Say hello")
        self.assertEqual(result.text, "Hello")
        self.assertEqual(
            post.call_args.args[0],
            "https://api.runcrate.ai/v1/chat/completions",
        )

    def test_reasoning_content_fills_empty_content(self):
        result = _extract_text(
            "nvidia", "nemotron",
            {"choices": [{"message": {"content": "", "reasoning_content": "ANSWER"}}]},
        )
        self.assertEqual(result.text, "ANSWER")

    def test_reasoning_fills_empty_content_when_reasoning_content_absent(self):
        result = _extract_text(
            "nvidia", "nemotron",
            {"choices": [{"message": {"content": "", "reasoning": "ANSWER"}}]},
        )
        self.assertEqual(result.text, "ANSWER")

    def test_content_is_preferred_over_reasoning_content(self):
        result = _extract_text(
            "nvidia", "nemotron",
            {"choices": [{"message": {"content": "ANSWER", "reasoning_content": "THOUGHT"}}]},
        )
        self.assertEqual(result.text, "ANSWER")

    def test_empty_content_and_reasoning_is_invalid(self):
        with self.assertRaises(ProviderError) as caught:
            _extract_text(
                "nvidia", "nemotron",
                {"choices": [{"message": {"content": "  ", "reasoning_content": ""}}]},
            )
        self.assertEqual(caught.exception.kind, FailureKind.INVALID_OUTPUT)

    def test_malformed_output_is_invalid(self):
        with self.assertRaises(ProviderError) as caught:
            _extract_text("gemini", "model", {"candidates": []})
        self.assertEqual(caught.exception.kind, FailureKind.INVALID_OUTPUT)

    def test_errors_do_not_include_secrets_or_response_body(self):
        from urllib.error import HTTPError
        from io import BytesIO
        error = HTTPError("https://host/?key=secret", 429, "quota", {}, BytesIO(b"secret response"))
        with patch("openfooty_agents.providers.http_adapters.urlopen", side_effect=error):
            from openfooty_agents.providers.http_adapters import _post
            with self.assertRaises(ProviderError) as caught:
                _post("https://host/?key=secret", {}, {}, 1)
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(caught.exception.kind, FailureKind.TRANSIENT)


    def test_cloudflare_daily_free_allocation_429_is_quota_exhausted(self):
        from urllib.error import HTTPError
        from io import BytesIO
        body = b'{"errors":[{"code":3036,"message":"You have used up your daily free allocation"}]}'
        error = HTTPError(
            "https://host/", 429, "limited", {"Retry-After": "60"}, BytesIO(body),
        )
        with patch("openfooty_agents.providers.http_adapters.urlopen", side_effect=error):
            from openfooty_agents.providers.http_adapters import _post
            with self.assertRaises(ProviderError) as caught:
                _post("https://host/", {}, {}, 1)
        self.assertEqual(caught.exception.kind, FailureKind.QUOTA_EXHAUSTED)
        self.assertTrue(caught.exception.daily_quota_exhausted)
        self.assertEqual(caught.exception.retry_after_seconds, 60.0)
        self.assertNotIn("daily free allocation", str(caught.exception))

    def test_quota_failure_falls_back_without_retrying_same_provider(self):
        from openfooty_agents.providers.http_adapters import ModelResponse
        from openfooty_agents.providers.http_adapters import ProviderError
        from openfooty_agents.providers.routing import FailureKind
        calls = []
        def fake(provider, prompt, **kwargs):
            calls.append(provider)
            if provider == "nvidia":
                raise ProviderError(provider, FailureKind.QUOTA_EXHAUSTED, 429)
            return ModelResponse(provider, "model", "ok")
        with patch("openfooty_agents.providers.http_adapters.generate", side_effect=fake):
            result = generate_with_fallback(("nvidia", "gemini"), "prompt")
        self.assertEqual(result.provider, "gemini")
        self.assertEqual(calls, ["nvidia", "gemini"])

    def test_refusal_does_not_fallback(self):
        from openfooty_agents.providers.http_adapters import ModelResponse, ProviderError
        from openfooty_agents.providers.routing import FailureKind
        calls = []
        def fake(provider, prompt, **kwargs):
            calls.append(provider)
            raise ProviderError(provider, FailureKind.REFUSAL)
        with patch("openfooty_agents.providers.http_adapters.generate", side_effect=fake):
            with self.assertRaises(ProviderError):
                generate_with_fallback(("nvidia", "gemini"), "prompt")
        self.assertEqual(calls, ["nvidia"])

    def test_transient_retries_once_then_falls_back(self):
        from openfooty_agents.providers.http_adapters import ModelResponse, ProviderError
        from openfooty_agents.providers.routing import FailureKind
        calls = []
        def fake(provider, prompt, **kwargs):
            calls.append(provider)
            if provider == "nvidia":
                raise ProviderError(provider, FailureKind.TRANSIENT, 503)
            return ModelResponse(provider, "model", "ok")
        with patch("openfooty_agents.providers.http_adapters.generate", side_effect=fake), patch(
            "openfooty_agents.providers.http_adapters.time.sleep"
        ):
            result = generate_with_fallback(("nvidia", "gemini"), "prompt")
        self.assertEqual(result.provider, "gemini")
        self.assertEqual(calls, ["nvidia", "nvidia", "gemini"])

    def test_retry_after_is_respected_for_short_rate_limits(self):
        from openfooty_agents.providers.http_adapters import ModelResponse, ProviderError
        from openfooty_agents.providers.routing import FailureKind
        calls = []
        def fake(provider, prompt, **kwargs):
            calls.append(provider)
            if len(calls) == 1:
                raise ProviderError(
                    provider, FailureKind.TRANSIENT, 429, retry_after_seconds=4,
                )
            return ModelResponse(provider, "model", "ok")
        with patch("openfooty_agents.providers.http_adapters.generate", side_effect=fake), patch(
            "openfooty_agents.providers.http_adapters.time.sleep"
        ) as sleep:
            result = generate_with_fallback(("cloudflare",), "prompt")
        self.assertEqual(result.provider, "cloudflare")
        self.assertEqual(calls, ["cloudflare", "cloudflare"])
        self.assertGreaterEqual(sleep.call_args.args[0], 4.0)
        self.assertLess(sleep.call_args.args[0], 5.1)

    def test_long_retry_after_defers_rate_limited_provider_without_early_retry(self):
        from openfooty_agents.providers.http_adapters import ModelResponse, ProviderError
        from openfooty_agents.providers.routing import FailureKind
        calls = []
        def fake(provider, prompt, **kwargs):
            calls.append(provider)
            if provider == "cloudflare":
                raise ProviderError(
                    provider, FailureKind.TRANSIENT, 429, retry_after_seconds=300,
                )
            return ModelResponse(provider, "model", "ok")
        with patch("openfooty_agents.providers.http_adapters.generate", side_effect=fake), patch(
            "openfooty_agents.providers.http_adapters.time.sleep"
        ) as sleep:
            result = generate_with_fallback(("cloudflare", "gemini"), "prompt")
        self.assertEqual(result.provider, "gemini")
        self.assertEqual(calls, ["cloudflare", "gemini"])
        sleep.assert_not_called()


class CloudflareStructuredFallbackIntegrationTests(unittest.TestCase):
    def test_provider_fallback_preserves_json_schema_for_cloudflare(self):
        schema = {
            "type": "OBJECT",
            "properties": {"summary": {"type": "STRING"}},
            "required": ["summary"],
        }
        expected = ModelResponse(
            "cloudflare", "@cf/zai-org/glm-4.7-flash", '{"summary":"ok"}',
            json_mode=True, schema_passed=True,
        )
        with patch(
            "openfooty_agents.providers.http_adapters.generate",
            return_value=expected,
        ) as adapter:
            result = generate_with_fallback(
                ("cloudflare",), "bounded prompt",
                response_mime_type="application/json", response_schema=schema,
            )
        self.assertEqual(result, expected)
        self.assertEqual(adapter.call_args.kwargs["response_mime_type"], "application/json")
        self.assertEqual(adapter.call_args.kwargs["response_schema"], schema)


class TaskAwareGeminiFallbackIntegrationTests(unittest.TestCase):
    def test_task_aware_provider_fallback_invokes_shared_gemini_router(self):
        from unittest.mock import patch
        from openfooty_agents.providers.http_adapters import generate_with_fallback
        expected = ModelResponse("gemini", "gemini-3.8-flash", "ok")
        schema = {"type": "OBJECT", "properties": {"summary": {"type": "STRING"}}, "required": ["summary"]}
        with patch(
            "openfooty_agents.providers.gemini_model_router.GitHubQuotaLedger"
        ) as ledger_factory, patch(
            "openfooty_agents.providers.gemini_model_router.generate_gemini_with_model_fallback",
            return_value=expected,
        ) as router:
            result = generate_with_fallback(
                ("gemini", "cloudflare"), "bounded prompt", task="engineering",
                response_mime_type="application/json", response_schema=schema,
            )
        self.assertEqual(result, expected)
        ledger_factory.assert_called_once_with()
        self.assertEqual(router.call_args.args[:2], ("engineering", "bounded prompt"))
        self.assertIn("ledger", router.call_args.kwargs)
        self.assertEqual(router.call_args.kwargs["response_mime_type"], "application/json")
        self.assertEqual(router.call_args.kwargs["response_schema"], schema)

    def test_a_caller_can_supply_its_own_gemini_quota_ledger(self):
        from unittest.mock import patch
        from openfooty_agents.providers.gemini_model_router import QuotaLedger
        from openfooty_agents.providers.http_adapters import generate_with_fallback

        expected = ModelResponse("gemini", "gemini-3.8-flash", "ok")
        local = QuotaLedger("/tmp/smoke-quota-ledger.json")
        with patch(
            "openfooty_agents.providers.gemini_model_router.GitHubQuotaLedger"
        ) as shared_factory, patch(
            "openfooty_agents.providers.gemini_model_router.generate_gemini_with_model_fallback",
            return_value=expected,
        ) as router:
            result = generate_with_fallback(
                ("gemini",), "bounded prompt", task="engineering",
                quota_ledger=local,
            )

        self.assertEqual(result, expected)
        shared_factory.assert_not_called()
        self.assertIs(router.call_args.kwargs["ledger"], local)


if __name__ == "__main__":
    unittest.main()


class RosterAllowlistContractTests(unittest.TestCase):
    """The roster decides which models may be routed; the allowlist decides which
    IDs the adapter will call. A roster entry the allowlist cannot contain is a
    model the router will refuse, so the two lists are checked against each other."""

    def test_every_verified_nvidia_model_is_selectable_when_allowlisted(self):
        roster = json.loads(
            (Path(__file__).resolve().parents[1] / "config" / "agent_roster.json").read_text()
        )
        verified = [
            entry["model_id"]
            for entry in roster["providers"]["nvidia"]["free_models"]
            if entry["status"].startswith("verified_live")
        ]
        self.assertEqual(len(verified), len(set(verified)))
        with patch.dict(os.environ, {
            "NVIDIA_FREE_MODELS": ",".join(verified),
            "NVIDIA_ZERO_COST_CONFIRMED": "true",
            "NVIDIA_FREE_DATA_POLICY_CONFIRMED": "true",
        }), patch(
            "openfooty_agents.providers.http_adapters._post",
            return_value={"choices": [{"message": {"content": "ok"}}]},
        ) as post:
            for model_id in verified:
                cfg = ProviderConfig(
                    "nvidia", "secret", model_id,
                    base_url=DEFAULT_ENDPOINTS["nvidia"], zero_cost_confirmed=True,
                )
                generate("nvidia", "Say hello", config=cfg)
                self.assertEqual(post.call_args.args[1]["model"], model_id)

    def test_a_model_outside_the_allowlist_is_refused(self):
        cfg = ProviderConfig(
            "nvidia", "secret", "nvidia/not-allowlisted",
            base_url=DEFAULT_ENDPOINTS["nvidia"], zero_cost_confirmed=True,
        )
        with patch.dict(os.environ, {
            "NVIDIA_FREE_MODELS": "nvidia/allowlisted",
            "NVIDIA_ZERO_COST_CONFIRMED": "true",
            "NVIDIA_FREE_DATA_POLICY_CONFIRMED": "true",
        }), patch("openfooty_agents.providers.http_adapters._post") as post:
            with self.assertRaises(ProviderError):
                generate("nvidia", "Say hello", config=cfg)
        self.assertFalse(post.called)
