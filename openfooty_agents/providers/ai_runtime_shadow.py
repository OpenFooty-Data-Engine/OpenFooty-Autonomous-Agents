"""Shadow-run the AI SDK sidecar beside the Python lane and record the parity.

`AI_RUNTIME=shadow` sends the same request to the sidecar after the Python lane has
already answered, and writes one comparison record. The Python answer is what the
caller receives in every case: an unreachable sidecar, a refusal, a timeout or a
different completion changes the record, never the result. Nothing here decides a
route, spends quota or touches the ledger.

`AI_RUNTIME=python` (the default) makes this a no-op with no socket opened, which is
also the rollback path: unset the variable and the sidecar is gone from the process.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .ai_runtime import AiRuntimeClient, RuntimeReply

SHADOW_MODE = "shadow"
DISABLED_MODE = "python"

ENVIRONMENT_KEY = "AI_RUNTIME"
URL_ENV = "AI_RUNTIME_URL"
TOKEN_ENV = "AI_RUNTIME_TOKEN"
TIMEOUT_ENV = "AI_RUNTIME_SHADOW_TIMEOUT_SECONDS"
LOG_ENV = "OPENFOOTY_AI_RUNTIME_PARITY_LOG"

DEFAULT_URL = "http://127.0.0.1:8791"
DEFAULT_TIMEOUT_SECONDS = 20.0
MAX_DETAIL_CHARS = 200

# The Python lane names a platform; the sidecar names a provider route. They agree
# on most names and differ where the sidecar has one route per wire protocol.
SIDECAR_PROVIDERS = {
    "workers-ai": "workers-ai",
    "cloudflare": "workers-ai",
    "gemini": "gemini",
    "nvidia": "nvidia",
    "openrouter": "openai-compatible",
    "ai_gateway": "ai-gateway",
    "ai-gateway": "ai-gateway",
    "runcrate": "openai-compatible",
    "zai": "openai-compatible",
    "kimi": "openai-compatible",
    "deepseek": "openai-compatible",
}

IDENTICAL = "identical"
DIFFERS = "differs"
UNAVAILABLE = "unavailable"
REFUSED = "refused"
UNSUPPORTED = "unsupported_provider"
MISCONFIGURED = "misconfigured"


@dataclass(frozen=True)
class ShadowConfig:
    url: str
    token: str
    timeout_seconds: float
    log_path: Path | None

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None) -> "ShadowConfig":
        values = os.environ if environ is None else environ
        raw_timeout = (values.get(TIMEOUT_ENV) or "").strip()
        try:
            timeout = float(raw_timeout) if raw_timeout else DEFAULT_TIMEOUT_SECONDS
        except ValueError:
            timeout = DEFAULT_TIMEOUT_SECONDS
        if timeout <= 0:
            timeout = DEFAULT_TIMEOUT_SECONDS
        log = (values.get(LOG_ENV) or "").strip()
        return cls(
            url=(values.get(URL_ENV) or DEFAULT_URL).strip(),
            token=(values.get(TOKEN_ENV) or "").strip(),
            timeout_seconds=timeout,
            log_path=Path(log) if log else None,
        )


def enabled(environ: Mapping[str, str] | None = None) -> bool:
    values = os.environ if environ is None else environ
    return (values.get(ENVIRONMENT_KEY) or "").strip().casefold() == SHADOW_MODE


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _trim(detail: object) -> str:
    text = detail if isinstance(detail, str) else ""
    return text[:MAX_DETAIL_CHARS]


def compare_reply(python_text: str, reply: RuntimeReply) -> dict[str, Any]:
    """Describe the sidecar side of one comparison without copying any text."""
    if not reply.ok:
        failure = {"ok": False, "kind": (reply.kind.value if reply.kind else "unknown"),
                   "detail": _trim(reply.detail)}
        if reply.status_code is not None:
            failure["status_code"] = reply.status_code
        return failure
    text = reply.text or ""
    return {
        "ok": True,
        "chars": len(text),
        "sha256": _digest(text),
        "identical": text == python_text,
    }


def record_path(record: Mapping[str, Any], config: ShadowConfig) -> None:
    """Write one record as a single JSON line, to the log file or to stdout.

    A shadow record describes shape and outcome. It never contains the prompt, the
    completion or the token, so the log is safe to attach to a run summary.
    """
    line = json.dumps(dict(record), sort_keys=True)
    if config.log_path is None:
        print(line, file=sys.stdout, flush=True)
        return
    try:
        config.log_path.parent.mkdir(parents=True, exist_ok=True)
        with config.log_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        # A shadow observation must not be able to fail the cycle it observes.
        print(line, file=sys.stdout, flush=True)


def observe(
    *,
    provider: str,
    model: str,
    prompt: str,
    python_text: str,
    schema: dict[str, Any] | None = None,
    system: str | None = None,
    max_output_tokens: int | None = None,
    environ: Mapping[str, str] | None = None,
    client: AiRuntimeClient | None = None,
) -> dict[str, Any] | None:
    """Run one shadow attempt and return the record; None when the mode is off."""
    values = os.environ if environ is None else environ
    if not enabled(values):
        return None
    config = ShadowConfig.from_environ(values)
    started = time.monotonic()
    record: dict[str, Any] = {
        "event": "ai_runtime_shadow",
        "provider": provider,
        "model": model,
        "mode": "object" if schema is not None else "text",
        "python": {"ok": True, "chars": len(python_text), "sha256": _digest(python_text)},
    }
    sidecar_provider = SIDECAR_PROVIDERS.get(provider.strip().lower())
    if sidecar_provider is None:
        record["parity"] = UNSUPPORTED
        record["duration_ms"] = 0
        record_path(record, config)
        return record
    record["sidecar_provider"] = sidecar_provider
    if client is None:
        try:
            client = AiRuntimeClient(config.url, config.token, timeout_seconds=config.timeout_seconds)
        except ValueError:
            # Loopback refused or the token is too short: no request is sent.
            record["parity"] = MISCONFIGURED
            record["duration_ms"] = 0
            record_path(record, config)
            return record
    try:
        reply = client.generate(
            provider=sidecar_provider, model=model, prompt=prompt,
            system=system, schema=schema, max_output_tokens=max_output_tokens,
        )
    except Exception as exc:  # noqa: BLE001 - an observer must never fail its cycle
        record["sidecar"] = {"ok": False, "kind": "unexplained", "detail": type(exc).__name__}
        record["parity"] = UNAVAILABLE
        record["duration_ms"] = int((time.monotonic() - started) * 1000)
        record_path(record, config)
        return record
    record["sidecar"] = compare_reply(python_text, reply)
    if reply.ok:
        record["parity"] = IDENTICAL if record["sidecar"]["identical"] else DIFFERS
    elif reply.status_code is not None and reply.status_code < 500:
        # The sidecar considered the request and declined it: a 4xx, or a 200 whose
        # body says ok=false (a model-level refusal). Anything without a status, or
        # a 5xx, means the lane could not answer and is an outage.
        record["parity"] = REFUSED
    else:
        record["parity"] = UNAVAILABLE
    record["duration_ms"] = int((time.monotonic() - started) * 1000)
    record_path(record, config)
    return record
