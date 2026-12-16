"""Optional Gemini Live API text-in/text-out adapter.

This uses the bidirectional Live API over the official Google GenAI SDK. It is
separate from generateContent and is intended for interactive coordination,
not bulk coding or unattended background execution.
"""
from __future__ import annotations

import asyncio
import os
from typing import Callable, Mapping

from openfooty_agents.providers.gemini_model_router import (
    GitHubQuotaLedger,
    LIVE_MODELS,
    TASK_MODEL_ORDER,
    choose_gemini_model,
)
from openfooty_agents.providers.http_adapters import ModelResponse, ProviderError
from openfooty_agents.providers.routing import FailureKind


class LiveOutputError(ValueError):
    """The Live response was refused or still failed validation after one retry."""


def _safe_error_kind(exc: Exception) -> tuple[FailureKind, int | None]:
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = getattr(exc, "code", None)
    if not isinstance(status, int):
        status = None
    if status == 429:
        return FailureKind.QUOTA_EXHAUSTED, status
    if status in (400, 401, 403, 404):
        return FailureKind.CONFIGURATION, status
    return FailureKind.TRANSIENT, status


async def generate_live_text(
    prompt: str,
    *,
    model: str | None = None,
    client=None,
    timeout_seconds: int = 45,
    environ: Mapping[str, str] | None = None,
    ledger=None,
    grounding: bool = False,
    validate: Callable[[str], None] | None = None,
) -> ModelResponse:
    """Send text through a free-allowlisted Gemini Live model and collect text.

    The caller may inject a compatible client for tests. Production calls lazily
    load the optional google-genai SDK and use GEMINI_API_KEY. No audio is
    recorded or played by this text-only adapter.
    """
    values = os.environ if environ is None else environ
    if ledger is None and client is None:
        ledger = GitHubQuotaLedger()
    if values.get("GEMINI_ZERO_COST_CONFIRMED", "").strip().lower() != "true":
        raise ProviderError("gemini", FailureKind.CONFIGURATION)
    if not isinstance(prompt, str) or not prompt.strip():
        raise ProviderError("gemini", FailureKind.INVALID_OUTPUT)
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or timeout_seconds < 1
    ):
        raise ValueError("timeout_seconds must be a positive integer")

    allowed = {
        item.strip()
        for item in values.get("GEMINI_FREE_MODELS", "").split(",")
        if item.strip()
    }
    live_allowed = allowed.intersection(LIVE_MODELS)
    if not live_allowed:
        raise ProviderError("gemini", FailureKind.CONFIGURATION)
    if model is None:
        choice = choose_gemini_model("live_audio", live_allowed, ledger=ledger)
        selected_model = choice.model
    else:
        selected_model = model.strip() if isinstance(model, str) else ""
        if selected_model not in LIVE_MODELS or selected_model not in live_allowed:
            raise ProviderError("gemini", FailureKind.CONFIGURATION)
    if ledger is not None and ledger.unavailable_until(selected_model) is not None:
        raise ProviderError("gemini", FailureKind.COOLDOWN)

    if client is None:
        api_key = values.get("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise ProviderError("gemini", FailureKind.CONFIGURATION)
        try:
            from google import genai
        except ImportError:
            raise ProviderError("gemini", FailureKind.CONFIGURATION) from None
        client = genai.Client(
            api_key=api_key,
            http_options={"api_version": "v1beta"},
        )

    live_config: dict[str, object] = {"response_modalities": ["TEXT"]}
    if grounding:
        # Live accepts the same Google Search tool shape as generateContent.
        live_config["tools"] = [{"google_search": {}}]

    async def send_user_text(session, text: str) -> None:
        # google-genai exposes both send_client_content and the older
        # send_realtime_input. Prefer the content API and fall back for
        # compatible test doubles or older SDK builds.
        sender = getattr(session, "send_client_content", None)
        if callable(sender):
            await sender(
                turns=[{"role": "user", "parts": [{"text": text}]}],
                turn_complete=True,
            )
            return
        await session.send_realtime_input(text=text)

    async def receive_turn(session) -> str:
        chunks: list[str] = []
        async for response in session.receive():
            content = getattr(response, "server_content", None)
            turn = getattr(content, "model_turn", None)
            for part in getattr(turn, "parts", ()) or ():
                value = getattr(part, "text", None)
                if isinstance(value, str) and value:
                    chunks.append(value)
            if getattr(content, "turn_complete", False):
                break
        return "".join(chunks).strip()

    async def exchange() -> str:
        async with client.aio.live.connect(
            model=selected_model,
            config=live_config,
        ) as session:
            await send_user_text(session, prompt)
            result = await receive_turn(session)
            refusal_terms = (
                "i can't assist", "i cannot assist", "i can't help", "i cannot help",
                "i'm unable to", "i am unable to", "blocked the response", "safety",
            )
            # Only a standalone reply can be a refusal. A JSON envelope may
            # legitimately quote the word "safety" in its evidence.
            if not result or (
                not result.lstrip().startswith("{")
                and any(term in result.casefold() for term in refusal_terms)
            ):
                raise LiveOutputError("model refused or returned no content")
            if validate is not None:
                try:
                    validate(result)
                except Exception as exc:
                    message = str(exc)
                    if any(term in message.casefold() for term in (
                        "refusal", "declined", "blocked the response", "safety",
                    )):
                        raise LiveOutputError(message) from None
                    repair = (
                        "CORRECTIVE FORMAT RETRY (one attempt only): Your previous "
                        "response failed validation with: " + message[:800] + ". Return "
                        "exactly one complete JSON object matching the required evidence "
                        "envelope. Do not explain outside JSON."
                    )
                    await send_user_text(session, repair)
                    result = await receive_turn(session)
                    try:
                        validate(result)
                    except Exception as retry_exc:
                        raise LiveOutputError(str(retry_exc)) from None
            return result

    try:
        result = await asyncio.wait_for(exchange(), timeout=timeout_seconds)
    except LiveOutputError:
        raise ProviderError("gemini", FailureKind.INVALID_OUTPUT) from None
    except asyncio.TimeoutError:
        if ledger is not None:
            ledger.mark_temporarily_unavailable(selected_model, 60)
        raise ProviderError("gemini", FailureKind.TRANSIENT) from None
    except ProviderError:
        raise
    except Exception as exc:
        kind, status = _safe_error_kind(exc)
        if ledger is not None:
            if kind is FailureKind.QUOTA_EXHAUSTED:
                retry_after = getattr(exc, "retry_after_seconds", None)
                daily = bool(getattr(exc, "daily_quota_exhausted", False))
                if daily or not isinstance(retry_after, (int, float)) or isinstance(retry_after, bool):
                    ledger.mark_daily_exhausted(selected_model)
                else:
                    ledger.mark_temporarily_unavailable(selected_model, retry_after)
            elif kind is FailureKind.TRANSIENT:
                retry_after = getattr(exc, "retry_after_seconds", 60)
                ledger.mark_temporarily_unavailable(selected_model, retry_after)
            elif kind is FailureKind.CONFIGURATION and status == 404:
                ledger.mark_temporarily_unavailable(selected_model, 3600)
        raise ProviderError("gemini", kind, status) from None

    if not result:
        raise ProviderError("gemini", FailureKind.INVALID_OUTPUT)
    return ModelResponse(provider="gemini", model=selected_model, text=result)
