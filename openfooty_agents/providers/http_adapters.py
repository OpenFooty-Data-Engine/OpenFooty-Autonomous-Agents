"""Small stdlib-only model adapters for configured free-tier endpoints.

No provider is assumed to have unlimited quota. Credentials and model IDs are
read from environment variables; callers must apply quota-aware routing.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
import random
import time
from typing import Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from openfooty_agents.providers.cooldowns import (
    DAILY_QUOTA_COOLDOWN_SECONDS, TRANSIENT_COOLDOWN_SECONDS,
)
from openfooty_agents.providers.ai_runtime_shadow import observe as observe_shadow
from openfooty_agents.providers.routing import FailureKind, classify_failure, choose_next

_MAX_INLINE_RETRY_AFTER_SECONDS = 30.0
_MAX_EXPONENTIAL_BACKOFF_SECONDS = 8.0
_PROVIDER_USAGE: dict[str, dict[str, int]] = {}


def reset_provider_usage() -> None:
    _PROVIDER_USAGE.clear()


def provider_usage_snapshot() -> dict[str, dict[str, int]]:
    return {name: dict(counts) for name, counts in _PROVIDER_USAGE.items()}


def _record_usage(provider: str, outcome: str) -> None:
    counts = _PROVIDER_USAGE.setdefault(provider, {})
    counts[outcome] = counts.get(outcome, 0) + 1


@dataclass(frozen=True)
class ModelResponse:
    provider: str
    model: str
    text: str
    finish_reason: str | None = None
    candidate_count: int | None = None
    text_part_count: int | None = None
    thought_part_count: int | None = None
    json_mode: bool = False
    schema_passed: bool = False


class ProviderError(RuntimeError):
    def __init__(
        self, provider: str, kind: FailureKind, status_code: int | None = None,
        *, retry_after_seconds: float | None = None,
        daily_quota_exhausted: bool = False,
        transient_cooldown: bool = False,
        response_shape: dict | None = None,
    ):
        self.response_shape = response_shape
        self.provider = provider
        self.kind = kind
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.daily_quota_exhausted = daily_quota_exhausted
        self.transient_cooldown = transient_cooldown
        super().__init__(f"{provider} request failed ({kind.value})")


@dataclass(frozen=True)
class ProviderConfig:
    provider: str
    api_key: str
    model: str
    base_url: str | None = None
    account_id: str | None = None
    zero_cost_confirmed: bool = False


ENV = {
    "gemini": ("GEMINI_API_KEY", "GEMINI_MODEL"),
    "cloudflare": ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_MODEL"),
    "nvidia": ("NVIDIA_API_KEY", "NVIDIA_MODEL"),
    "zai": ("ZAI_API_KEY", "ZAI_MODEL"),
    "kimi": ("KIMI_API_KEY", "KIMI_MODEL"),
    "deepseek": ("DEEPSEEK_API_KEY", "DEEPSEEK_MODEL"),
    # Kilo's anonymous route needs no API key; the model is pinned to a free ID.
    "kilo": ("", "KILO_FREE_MODEL"),
    # Free-tier gateways. Each selected model must also appear in the
    # provider's *_FREE_MODELS allowlist; see FREE_MODEL_ALLOWLIST_ENV.
    "openrouter": ("OPENROUTER_API_KEY", "OPENROUTER_MODEL"),
    "runcrate": ("RUNCRATE_API_KEY", "RUNCRATE_MODEL"),
    # The owner's own OpenAI-compatible gateway. It is not the Vercel AI SDK:
    # that is packages/ai-runtime, which keeps the AI_SDK_* namespace.
    "ai_gateway": ("AI_GATEWAY_API_KEY", "AI_GATEWAY_MODEL"),
}
# Direct Kimi/DeepSeek and unverified Z.ai routes are disabled under the $0 policy.
DISABLED_PROVIDERS = frozenset({"kimi", "deepseek", "zai"})
ZERO_COST_CONFIRMATION_ENV = {
    "gemini": "GEMINI_ZERO_COST_CONFIRMED",
    "cloudflare": "CLOUDFLARE_ZERO_COST_CONFIRMED",
    "nvidia": "NVIDIA_ZERO_COST_CONFIRMED",
    "kilo": "KILO_FREE_ZERO_COST_CONFIRMED",
    "openrouter": "OPENROUTER_ZERO_COST_CONFIRMED",
    "runcrate": "RUNCRATE_ZERO_COST_CONFIRMED",
    "ai_gateway": "AI_GATEWAY_ZERO_COST_CONFIRMED",
}
# Providers that may only use an explicitly listed free model. The owner sets
# the allowlist, so a paid model ID cannot be selected by accident.
FREE_MODEL_ALLOWLIST_ENV = {
    "nvidia": "NVIDIA_FREE_MODELS",
    "openrouter": "OPENROUTER_FREE_MODELS",
    "runcrate": "RUNCRATE_FREE_MODELS",
    "ai_gateway": "AI_GATEWAY_FREE_MODELS",
}
# NVIDIA NIM reasoning models spend a small completion budget on reasoning and
# return an empty content field, so the adapter reserves room for the answer.
NVIDIA_MIN_OUTPUT_TOKENS = 4096
# The tested NIM models honour this switch by skipping hidden reasoning tokens,
# which otherwise consume the whole budget on a long JSON prompt and leave content
# empty. Models that ignore it answer exactly as before, so it is safe to send;
# the output-token floor stays in place for the models that ignore it.
NVIDIA_NO_THINKING = {"chat_template_kwargs": {"enable_thinking": False}}
# Providers whose upstream terms require a separate owner attestation before use.
DATA_POLICY_CONFIRMATION_ENV = {
    "nvidia": "NVIDIA_FREE_DATA_POLICY_CONFIRMED",
}
# These providers use an anonymous or keyless route; no *_API_KEY is required.
NO_KEY_REQUIRED_PROVIDERS = frozenset({"kilo", "ovhcloud", "llm7", "pollinations", "ai_gateway"})


DEFAULT_ENDPOINTS = {
    "nvidia": "https://integrate.api.nvidia.com/v1",
    "zai": "https://api.z.ai/api/paas/v4",
    "kimi": "https://api.moonshot.ai/v1",
    "deepseek": "https://api.deepseek.com",
    "kilo": "https://ai-gateway.kilo.ai/api/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "runcrate": "https://api.runcrate.ai/v1",
}


def _free_model_allowlist(name: str, values: Mapping[str, str]) -> tuple[str, ...]:
    raw = values.get(FREE_MODEL_ALLOWLIST_ENV.get(name, ""), "")
    return tuple(dict.fromkeys(item.strip() for item in raw.split(",") if item.strip()))


def _pinned_base_url(name: str, values: Mapping[str, str]) -> str:
    # Free vendor gateways are pinned in code. ai_gateway is the exception: the
    # owner supplies the gateway URL it runs.
    if name == "ai_gateway":
        return values.get("AI_GATEWAY_BASE_URL", "").strip()
    return DEFAULT_ENDPOINTS.get(name, "")


def load_provider_config(provider: str, environ: Mapping[str, str] | None = None) -> ProviderConfig:
    values = os.environ if environ is None else environ
    name = provider.strip().lower()
    if name not in ENV or name in DISABLED_PROVIDERS:
        raise ProviderError(name or "unknown", FailureKind.CONFIGURATION)
    # Credentials alone never authorize a provider. The account owner must
    # explicitly confirm this exact provider/model account cannot incur spend.
    confirmation_name = ZERO_COST_CONFIRMATION_ENV.get(name)
    if not confirmation_name or values.get(confirmation_name, "").strip().lower() != "true":
        raise ProviderError(name, FailureKind.CONFIGURATION)
    data_policy_name = DATA_POLICY_CONFIRMATION_ENV.get(name)
    if data_policy_name and values.get(data_policy_name, "").strip().lower() != "true":
        raise ProviderError(name, FailureKind.CONFIGURATION)
    key_name, model_name = ENV[name]
    model = values.get(model_name, "").strip()
    if name == "kilo":
        # Anonymous Kilo access is limited to exact :free models. Do not use
        # kilo-auto/free: its upstream provider can change without this repo's
        # review, including to providers with broader data-use terms.
        if values.get("KILO_FREE_DATA_POLICY_CONFIRMED", "").strip().lower() != "true":
            raise ProviderError(name, FailureKind.CONFIGURATION)
        model = model or "recursive/flint-v1.1:free"
        if model != "recursive/flint-v1.1:free":
            raise ProviderError(name, FailureKind.CONFIGURATION)
        return ProviderConfig(
            name, "", model,
            base_url=DEFAULT_ENDPOINTS[name],
            zero_cost_confirmed=True,
        )
    key = values.get(key_name, "").strip()
    if (not key and name not in NO_KEY_REQUIRED_PROVIDERS) or (
        not model and name not in FREE_MODEL_ALLOWLIST_ENV
    ):
        raise ProviderError(name, FailureKind.CONFIGURATION)
    if name in FREE_MODEL_ALLOWLIST_ENV:
        allowlist = _free_model_allowlist(name, values)
        model = model or (allowlist[0] if allowlist else "")
        if not allowlist or model not in allowlist:
            raise ProviderError(name, FailureKind.CONFIGURATION)
        if name == "openrouter" and not model.endswith(":free"):
            raise ProviderError(name, FailureKind.CONFIGURATION)
        # Pin the documented endpoint so a free-tier key cannot be pointed at
        # a paid gateway through a *_BASE_URL override.
        base_url = _pinned_base_url(name, values)
        if not base_url:
            raise ProviderError(name, FailureKind.CONFIGURATION)
        return ProviderConfig(
            name, key, model,
            base_url=base_url,
            zero_cost_confirmed=True,
        )
    if name == "cloudflare":
        account_id = values.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
        if not account_id:
            raise ProviderError(name, FailureKind.CONFIGURATION)
        return ProviderConfig(name, key, model, account_id=account_id, zero_cost_confirmed=True)
    base_url = values.get(f"{name.upper()}_BASE_URL", DEFAULT_ENDPOINTS.get(name, "")).strip()
    if name != "gemini" and not base_url:
        raise ProviderError(name, FailureKind.CONFIGURATION)
    return ProviderConfig(name, key, model, base_url=base_url or None, zero_cost_confirmed=True)


def _post(
    url: str,
    payload: dict | None,
    headers: dict[str, str],
    timeout: int,
    *,
    method: str = "POST",
    allow_list: bool = False,
) -> dict | list:
    """Send one JSON request; ``payload=None`` sends a bodyless request.

    ``GET`` is supported for read-only provider endpoints such as an OpenHands
    conversation status, and ``allow_list`` accepts the bare JSON arrays some of
    those endpoints return. Error classification is shared so every adapter
    reads quota, permission and transient failures the same way.
    """
    request_headers = {"Accept": "application/json", **headers}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    request = Request(
        url,
        data=data,
        headers=request_headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        # Parse only quota metadata and Retry-After. Never log or expose the
        # provider body, URL, headers, or credential material.
        body = ""
        try:
            body = exc.read(65536).decode("utf-8", errors="replace")
        except (OSError, AttributeError):
            pass
        try:
            error_payload = json.loads(body) if body else {}
        except json.JSONDecodeError:
            error_payload = {}

        def strings(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for nested in value.values():
                    yield from strings(nested)
            elif isinstance(value, list):
                for nested in value:
                    yield from strings(nested)

        metadata = " ".join(strings(error_payload)).casefold()
        compact_metadata = metadata.replace("_", "").replace("-", "").replace(" ", "")
        daily_exhausted = any(token in compact_metadata for token in (
            "perday", "dailyquota", "requestsperday", "rpd",
            # Cloudflare Workers AI documents internal code 3036 and the
            # explicit "daily free allocation" message for exhausted neurons.
            "dailyfreeallocation", "3036",
        ))
        retry_after = None
        header = exc.headers.get("Retry-After") if exc.headers else None
        if header:
            try:
                retry_after = max(0.0, float(header))
            except (TypeError, ValueError):
                try:
                    from email.utils import parsedate_to_datetime
                    from datetime import datetime, timezone
                    retry_time = parsedate_to_datetime(header)
                    retry_after = max(0.0, (retry_time - datetime.now(timezone.utc)).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    retry_after = None
        failure_kind = (
            FailureKind.QUOTA_EXHAUSTED if daily_exhausted
            else classify_failure(exc.code, metadata)
        )
        raise ProviderError(
            "provider", failure_kind, exc.code,
            retry_after_seconds=retry_after,
            daily_quota_exhausted=daily_exhausted,
        ) from None
    except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
        raise ProviderError("provider", FailureKind.TRANSIENT) from None
    if not isinstance(result, (dict, list) if allow_list else dict):
        raise ProviderError("provider", FailureKind.INVALID_OUTPUT)
    return result


def _cloudflare_json_schema(schema: dict) -> dict:
    """Convert Gemini's uppercase schema type names to standard JSON Schema."""
    def normalize(value):
        if isinstance(value, dict):
            return {
                key: (item.lower() if key == "type" and isinstance(item, str) else normalize(item))
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [normalize(item) for item in value]
        return value

    return normalize(schema)


def _extract_text(provider: str, model: str, payload: dict, *, json_mode: bool = False, schema_passed: bool = False) -> ModelResponse:
    try:
        finish_reason = None
        candidate_count = None
        text_part_count = None
        thought_part_count = None
        if provider == "gemini":
            candidates = payload["candidates"]
            candidate_count = len(candidates) if isinstance(candidates, list) else None
            candidate = candidates[0]
            finish_reason = candidate.get("finishReason") if isinstance(candidate, dict) else None
            parts = candidate["content"]["parts"]
            text_part_count = sum(1 for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str) and part.get("thought") is not True)
            thought_part_count = sum(1 for part in parts if isinstance(part, dict) and part.get("thought") is True)
            # Gemini thinking-capable models may return internal reasoning as
            # separate Part objects marked thought=true. Those parts are not
            # the user-facing answer and must never be concatenated into a
            # structured JSON response before strict patch parsing.
            value = "".join(
                part["text"]
                for part in parts
                if (
                    isinstance(part, dict)
                    and isinstance(part.get("text"), str)
                    and part.get("thought") is not True
                )
            )
        elif provider == "cloudflare":
            # Workers AI's model-specific synchronous output for GLM-4.7 Flash
            # uses the chat-completions shape (id/object/choices/usage) inside
            # the REST envelope's "result". Older text-generation models use
            # {"result": {"response": "..."}}; retain that compatible shape too.
            result = payload.get("result")
            if isinstance(result, dict):
                choices = result.get("choices")
                if isinstance(choices, list) and choices:
                    message = choices[0].get("message") if isinstance(choices[0], dict) else None
                    value = message.get("content") if isinstance(message, dict) else None
                else:
                    value = result.get("response")
            else:
                # Some compatible proxies return an unwrapped chat completion.
                choices = payload.get("choices")
                if isinstance(choices, list) and choices:
                    message = choices[0].get("message") if isinstance(choices[0], dict) else None
                    value = message.get("content") if isinstance(message, dict) else None
                else:
                    value = None
        elif provider == "openrouter":
            # OpenRouter can return provider errors inside an HTTP 200 JSON
            # envelope. Treat those as provider failures, not malformed model
            # text, so routing can make a bounded retry or use an explicit
            # configured fallback. Never include upstream messages in logs.
            error = payload.get("error")
            choices = payload.get("choices")
            if not isinstance(error, dict) and isinstance(choices, list) and choices:
                first_choice = choices[0]
                error = first_choice.get("error") if isinstance(first_choice, dict) else None
            if isinstance(error, dict):
                raw_code = error.get("code")
                status_code = None
                if isinstance(raw_code, int) and not isinstance(raw_code, bool):
                    status_code = raw_code
                elif isinstance(raw_code, str) and raw_code.isdigit():
                    status_code = int(raw_code)
                raw_message = error.get("message", "")
                message_text = raw_message if isinstance(raw_message, str) else ""
                kind = classify_failure(status_code, message_text)
                if kind is FailureKind.UNKNOWN:
                    # An unclassified upstream error is a configuration issue
                    # only when it carries a stable client-side status.
                    kind = FailureKind.CONFIGURATION if status_code and status_code < 500 else FailureKind.TRANSIENT
                raise ProviderError(provider, kind, status_code)
            if not isinstance(choices, list) or not choices:
                shape = {
                    "top_level_keys": sorted(str(key) for key in payload.keys())[:24],
                    "choices_type": type(choices).__name__,
                    "error_type": type(payload.get("error")).__name__,
                }
                for field in ("data", "result", "response", "output"):
                    nested = payload.get(field)
                    if isinstance(nested, dict):
                        shape[field + "_keys"] = sorted(str(key) for key in nested.keys())[:24]
                    elif nested is not None:
                        shape[field + "_type"] = type(nested).__name__
                raise ProviderError(provider, FailureKind.INVALID_OUTPUT, response_shape=shape)
            first_choice = choices[0]
            message = first_choice.get("message") if isinstance(first_choice, dict) else None
            finish_reason = first_choice.get("finish_reason") if isinstance(first_choice, dict) else None
            value = message.get("content") if isinstance(message, dict) else None
            if not isinstance(value, str) and not isinstance(value, list):
                shape = {
                    "top_level_keys": sorted(str(key) for key in payload.keys())[:24],
                    "choice_keys": sorted(str(key) for key in first_choice.keys())[:24]
                    if isinstance(first_choice, dict) else [],
                    "message_type": type(message).__name__,
                    "message_keys": sorted(str(key) for key in message.keys())[:24]
                    if isinstance(message, dict) else [],
                    "content_type": type(value).__name__,
                }
                raise ProviderError(provider, FailureKind.INVALID_OUTPUT, response_shape=shape)
            if isinstance(value, list):
                # Accept OpenAI-compatible text content parts without treating
                # non-text image/audio parts as answer text.
                value = "".join(
                    part.get("text", "")
                    for part in value
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                )
        else:
            message = payload["choices"][0]["message"]
            value = message.get("content") if isinstance(message, dict) else None
            # NVIDIA NIM and vLLM report the answer in reasoning_content (or
            # reasoning) with an empty content field for reasoning models.
            if not isinstance(value, str) or not value.strip():
                for key in ("reasoning_content", "reasoning"):
                    candidate = message.get(key) if isinstance(message, dict) else None
                    if isinstance(candidate, str) and candidate.strip():
                        value = candidate
                        break
        if not isinstance(value, str) or not value.strip():
            raise ValueError("empty model response")
        return ModelResponse(provider, model, value.strip(), finish_reason, candidate_count, text_part_count, thought_part_count, json_mode, schema_passed)
    except (KeyError, IndexError, TypeError, ValueError):
        raise ProviderError(provider, FailureKind.INVALID_OUTPUT) from None


def generate(
    provider: str,
    prompt: str,
    *,
    config: ProviderConfig | None = None,
    timeout_seconds: int = 45,
    max_tokens: int = 2048,
    response_mime_type: str | None = None,
    response_schema: dict | None = None,
    grounding: bool = False,
) -> ModelResponse:
    """Generate one response; no hidden retries and no fallback around refusals."""
    name = provider.strip().lower()
    if name in DISABLED_PROVIDERS:
        raise ProviderError(name, FailureKind.CONFIGURATION)
    if grounding and name != "gemini":
        raise ValueError("Grounding requires the Gemini generateContent route")
    selected = config or load_provider_config(name)
    confirmation_name = ZERO_COST_CONFIRMATION_ENV.get(name)
    data_policy_name = DATA_POLICY_CONFIRMATION_ENV.get(name)
    # Re-check at the final call boundary so a manually constructed config
    # cannot bypass the explicit owner zero-cost attestation.
    if (
        selected.provider != name
        or selected.zero_cost_confirmed is not True
        or not confirmation_name
        or os.environ.get(confirmation_name, "").strip().lower() != "true"
        or (
            data_policy_name is not None
            and os.environ.get(data_policy_name, "").strip().lower() != "true"
        )
        or name in DISABLED_PROVIDERS
        or (name == "kilo" and os.environ.get("KILO_FREE_DATA_POLICY_CONFIRMED", "").strip().lower() != "true")
        or (
            name == "kilo"
            and (
                selected.model != "recursive/flint-v1.1:free"
                or selected.base_url != DEFAULT_ENDPOINTS["kilo"]
                or selected.api_key != ""
            )
        )
        or (
            name in FREE_MODEL_ALLOWLIST_ENV
            and (
                selected.model not in _free_model_allowlist(name, os.environ)
                or selected.base_url != _pinned_base_url(name, os.environ)
                or (name not in NO_KEY_REQUIRED_PROVIDERS and not selected.api_key.strip())
                or (name == "openrouter" and not selected.model.endswith(":free"))
            )
        )
    ):
        raise ProviderError(name, FailureKind.CONFIGURATION)
    if not isinstance(prompt, str) or not prompt.strip():
        raise ProviderError(name, FailureKind.INVALID_OUTPUT)
    if response_mime_type not in (None, "application/json"):
        raise ValueError("Only JSON response mode is supported")
    if response_schema is not None and (
        response_mime_type != "application/json" or not isinstance(response_schema, dict)
    ):
        raise ValueError("A JSON response schema requires application/json response mode")
    if name == "gemini" and "-live" in selected.model:
        raise ProviderError(name, FailureKind.CONFIGURATION)
    if isinstance(timeout_seconds, bool) or timeout_seconds < 1 or isinstance(max_tokens, bool) or max_tokens < 1:
        raise ValueError("Timeout and token limit must be positive integers")

    if name == "gemini":
        url = "https://generativelanguage.googleapis.com/v1beta/models/" + quote(selected.model, safe="") + ":generateContent"
        generation_config = {"maxOutputTokens": max_tokens, "thinkingConfig": {"thinkingLevel": "LOW"}}
        if response_mime_type:
            generation_config["responseMimeType"] = response_mime_type
        if response_schema is not None:
            generation_config["responseSchema"] = response_schema
        payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": generation_config}
        if grounding:
            # Gemini generateContent Google Search grounding. Omitted entirely
            # when the caller did not opt in, so a plain request never silently
            # acquires a tool block.
            payload["tools"] = [{"google_search": {}}]
        headers = {"x-goog-api-key": selected.api_key}
    elif name == "cloudflare":
        url = (
            "https://api.cloudflare.com/client/v4/accounts/"
            + quote(selected.account_id or "", safe="")
            + "/ai/run/"
            + quote(selected.model, safe="/:@")
        )
        payload = {"messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens}
        # GLM-4.7 Flash enables reasoning by default. On short bounded calls,
        # reasoning can consume the output budget and leave message.content
        # empty. Disable thinking for this model when a plain text response is
        # required (e.g. health checks and ordinary agent prompts).
        if selected.model == "@cf/zai-org/glm-4.7-flash":
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        # Workers AI accepts OpenAI-compatible response_format for JSON mode.
        # Keep the same strict proposal schema across Gemini and Cloudflare;
        # the patch parser remains the final authority even when a model
        # advertises structured output.
        if response_mime_type == "application/json":
            if response_schema is None:
                payload["response_format"] = {"type": "json_object"}
            else:
                normalized_schema = _cloudflare_json_schema(response_schema)
                if selected.model == "@cf/zai-org/glm-4.7-flash":
                    # GLM-4.7's model-specific schema requires a named
                    # json_schema wrapper (name/schema/strict), unlike the
                    # generic Workers AI JSON Mode shape.
                    json_schema = {
                        "name": "openfooty_code_patch_proposal",
                        "schema": normalized_schema,
                        "strict": True,
                    }
                else:
                    json_schema = normalized_schema
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": json_schema,
                }
        headers = {"Authorization": f"Bearer {selected.api_key}"}
    elif name == "kilo":
        # Kilo documents anonymous access for :free models. No Authorization
        # header is sent, and no dynamic/paid router or fallback is requested.
        url = (selected.base_url or "").rstrip("/") + "/chat/completions"
        payload = {
            "model": selected.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": 0,
        }
        if response_mime_type == "application/json":
            # Flint advertises response_format but not structured_outputs;
            # request JSON mode only and leave schema enforcement to the
            # repository's strict downstream parser.
            payload["response_format"] = {"type": "json_object"}
        headers = {}
    elif name == "openrouter":
        url = (selected.base_url or "").rstrip("/") + "/chat/completions"
        # Muse Ember 1.1 spends part of its completion budget on mandatory
        # reasoning. A tiny max_tokens value can be consumed entirely by
        # reasoning, leaving message.content null. Reserve at least 2048
        # completion tokens for this exact model; keep other models' budgets
        # unchanged and retain the pinned free-only provider route.
        output_budget = max_tokens
        if selected.model == "meta/muse-ember-1.1:free":
            output_budget = max(output_budget, 2048)
        payload = {
            "model": selected.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": output_budget,
            "provider": {"allow_fallbacks": False},
            "temperature": 0,
        }
        if selected.model == "meta/muse-ember-1.1:free":
            payload["reasoning"] = {"effort": "minimal"}
        if response_mime_type == "application/json":
            if response_schema is None:
                payload["response_format"] = {"type": "json_object"}
            else:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "openfooty_code_patch_proposal",
                        "schema": _cloudflare_json_schema(response_schema),
                        "strict": True,
                    },
                }
        headers = {"Authorization": f"Bearer {selected.api_key}"}
    elif name == "nvidia":
        url = (selected.base_url or "").rstrip("/") + "/chat/completions"
        payload = {
            "model": selected.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max(max_tokens, NVIDIA_MIN_OUTPUT_TOKENS),
            "temperature": 0,
        }
        # Reasoning spends the completion budget before any JSON is emitted: on a
        # 9.5k-character review prompt, a 4096-token reply came back as 4096
        # reasoning tokens and an empty content field. Models that honour the
        # switch answer in about 2s instead of about 50s; models that ignore it
        # return the same reply as before, so it is safe to send for every model.
        # NIM accepts OpenAI-compatible response_format. The schema is sent in
        # standard JSON Schema (lowercase types); a Gemini-style uppercase
        # schema is rejected with "Failed to compile json grammar".
        if response_mime_type == "application/json":
            payload.update(NVIDIA_NO_THINKING)
            if response_schema is None:
                payload["response_format"] = {"type": "json_object"}
            else:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "openfooty_response",
                        "schema": _cloudflare_json_schema(response_schema),
                        "strict": True,
                    },
                }
        headers = {"Authorization": f"Bearer {selected.api_key}"}
    else:
        url = (selected.base_url or "").rstrip("/") + "/chat/completions"
        payload = {
            "model": selected.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
        }
        headers = (
            {"Authorization": f"Bearer {selected.api_key}"}
            if selected.api_key.strip() else {}
        )

    try:
        response = _post(url, payload, headers, timeout_seconds)
    except ProviderError as exc:
        if exc.provider == "provider":
            # Kilo's anonymous free allowance is IP-scoped. Treat every 429 as
            # exhausted for this invocation; do not retry the same IP window.
            if name == "kilo" and exc.status_code == 429:
                raise ProviderError(name, FailureKind.QUOTA_EXHAUSTED, 429) from None
            raise ProviderError(
                name, exc.kind, exc.status_code,
                retry_after_seconds=exc.retry_after_seconds,
                daily_quota_exhausted=exc.daily_quota_exhausted,
            ) from None
        raise
    return _extract_text(
        name, selected.model, response,
        json_mode=response_mime_type == "application/json",
        # Kilo supports JSON mode, not advertised JSON-schema enforcement.
        schema_passed=response_schema is not None and name != "kilo",
    )



def generate_with_fallback(
    providers: tuple[str, ...] | list[str],
    prompt: str,
    *,
    timeout_seconds: int = 45,
    max_tokens: int = 2048,
    task: str | None = None,
    response_mime_type: str | None = None,
    response_schema: dict | None = None,
    cooldown_ledger=None,
    model_overrides: Mapping[str, str] | None = None,
    grounding: bool = False,
    quota_ledger=None,
) -> ModelResponse:
    """Try configured providers with bounded, Retry-After-aware backoff.

    Explicit daily quota exhaustion skips a provider. Short-lived rate limits and
    transient errors receive one bounded retry; long Retry-After windows defer
    that provider and use only the next explicitly configured provider. No paid
    or unlisted provider is ever added. ``model_overrides`` pins one exact
    model per provider so two roles can use two models from the same platform.
    ``quota_ledger`` lets a caller that must not touch shared quota state, such
    as the read-only smoke probe, supply its own ledger.
    """
    ordered = tuple(dict.fromkeys(
        name.strip().lower() for name in providers
        if isinstance(name, str) and name.strip()
    ))
    if not ordered:
        raise ProviderError("none", FailureKind.CONFIGURATION)
    if grounding:
        # Grounding is a Gemini generateContent tool. Never fall through to a
        # provider that would silently drop the tool and return ungrounded text.
        ordered = tuple(name for name in ordered if name == "gemini")
        if not ordered:
            raise ValueError("Grounding requires the Gemini generateContent route")
    if cooldown_ledger is not None:
        available = tuple(
            name for name in ordered
            if cooldown_ledger.unavailable_until(name) is None
        )
        if not available:
            raise ProviderError(ordered[0], FailureKind.COOLDOWN)
        ordered = available
    current = ordered[0]
    attempt = 1
    attempts_by_provider: dict[str, int] = {}
    while current is not None:
        attempts_by_provider[current] = attempt
        try:
            if current == "gemini" and task is not None:
                # Import lazily to avoid a module cycle: the Gemini router uses
                # this adapter for the final HTTP request.
                from openfooty_agents.providers.gemini_model_router import (
                    GitHubQuotaLedger, generate_gemini_with_model_fallback,
                )
                response = generate_gemini_with_model_fallback(
                    task, prompt,
                    ledger=quota_ledger if quota_ledger is not None else GitHubQuotaLedger(),
                    timeout_seconds=timeout_seconds,
                    max_tokens=max_tokens,
                    response_mime_type=response_mime_type,
                    response_schema=response_schema,
                    preferred_model=(model_overrides or {}).get("gemini"),
                    grounding=grounding,
                )
            else:
                pinned = (model_overrides or {}).get(current)
                response = generate(
                    current, prompt,
                    config=(
                        replace(load_provider_config(current), model=pinned)
                        if pinned else None
                    ),
                    timeout_seconds=timeout_seconds,
                    max_tokens=max_tokens,
                    response_mime_type=(
                        response_mime_type if current in ("gemini", "cloudflare", "nvidia", "openrouter") else None
                    ),
                    response_schema=(
                        response_schema if current in ("gemini", "cloudflare", "nvidia", "openrouter") else None
                    ),
                    grounding=grounding,
                )
            _record_usage(current, "success")
            if cooldown_ledger is not None:
                cooldown_ledger.clear(current)
            # AI_RUNTIME=shadow replays this request on the sidecar and records the
            # comparison; the answer returned here is the Python lane's either way.
            observe_shadow(
                provider=current, model=response.model, prompt=prompt,
                python_text=response.text, schema=response_schema,
                max_output_tokens=max_tokens,
            )
            return response
        except ProviderError as exc:
            _record_usage(current, exc.kind.value)
            if cooldown_ledger is not None:
                seconds = exc.retry_after_seconds
                if seconds is None:
                    if exc.kind is FailureKind.QUOTA_EXHAUSTED:
                        seconds = DAILY_QUOTA_COOLDOWN_SECONDS
                    elif exc.kind is FailureKind.TRANSIENT:
                        seconds = TRANSIENT_COOLDOWN_SECONDS
                if seconds is not None:
                    cooldown_ledger.defer(current, seconds)
            decision = choose_next(
                ordered, current, exc.kind, attempt,
                attempts_by_provider=attempts_by_provider,
            )
            if decision.terminal or decision.provider is None or decision.attempt is None:
                raise
            if decision.provider == current:
                if exc.retry_after_seconds is not None:
                    delay = max(0.0, float(exc.retry_after_seconds))
                else:
                    delay = min(
                        _MAX_EXPONENTIAL_BACKOFF_SECONDS,
                        float(2 ** max(0, attempt - 1)),
                    )
                if delay > _MAX_INLINE_RETRY_AFTER_SECONDS:
                    # Never retry before the provider's requested time. Defer
                    # this provider to a later coordinator cycle and use only
                    # an explicitly configured fallback in this cycle.
                    decision = choose_next(
                        ordered, current, FailureKind.TRANSIENT,
                        max(attempt, 2), attempts_by_provider=attempts_by_provider,
                    )
                    if decision.terminal or decision.provider is None or decision.attempt is None:
                        raise
                elif delay > 0:
                    jitter = random.uniform(0.0, min(1.0, delay * 0.25))
                    time.sleep(delay + jitter)
            current, attempt = decision.provider, decision.attempt
    raise ProviderError("none", FailureKind.UNKNOWN)
