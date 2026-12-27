"""Client for the AI SDK sidecar: one attempt, one model, no policy.

The sidecar executes a single call and reports what happened. Routing, quota,
cooldown and fallback stay in Python, so every decision that costs money or
changes provider is written to the ledger by the code that owns the ledger.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from .routing import FailureKind

_LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})
_MIN_TOKEN_LENGTH = 16


@dataclass(frozen=True)
class RuntimeReply:
    """One attempt's outcome, shaped like a provider reply the lanes already read."""

    ok: bool
    text: str = ""
    value: Any = None
    kind: FailureKind | None = None
    detail: str = ""
    usage: dict[str, Any] | None = None
    # Present only when the sidecar answered with an HTTP status; a transport
    # failure leaves it None, which callers use to tell a refusal from an outage.
    status_code: int | None = None


def _is_loopback(host: str) -> bool:
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _kind_from(value: object) -> FailureKind:
    if isinstance(value, str):
        try:
            return FailureKind(value)
        except ValueError:
            return FailureKind.UNKNOWN
    return FailureKind.UNKNOWN


class AiRuntimeClient:
    """Talks to the loopback sidecar; refuses to send its token anywhere else."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout_seconds: float = 60.0,
        allow_remote: bool = False,
    ) -> None:
        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("AI runtime base_url must be an http(s) URL")
        if not allow_remote and not _is_loopback(parsed.hostname):
            raise ValueError(
                "AI runtime base_url must be loopback; set allow_remote to override deliberately"
            )
        if not isinstance(token, str) or len(token) < _MIN_TOKEN_LENGTH:
            raise ValueError(f"AI runtime token must be at least {_MIN_TOKEN_LENGTH} characters")
        self._url = base_url.rstrip("/") + "/v1/generate"
        self._token = token
        self._timeout = timeout_seconds

    def generate(
        self,
        *,
        provider: str,
        model: str,
        prompt: str,
        system: str | None = None,
        schema: dict[str, Any] | None = None,
        max_output_tokens: int | None = None,
        mode: str | None = None,
    ) -> RuntimeReply:
        if mode is None:
            mode = "object" if schema is not None else "text"
        payload: dict[str, Any] = {
            "provider": provider,
            "model": model,
            "prompt": prompt,
            "mode": mode,
        }
        if system is not None:
            payload["system"] = system
        if schema is not None:
            payload["schema"] = schema
        if max_output_tokens is not None:
            payload["max_output_tokens"] = max_output_tokens
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self._url,
            data=body,
            method="POST",
            headers={
                "authorization": f"Bearer {self._token}",
                "content-type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                return self._reply(json.loads(response.read().decode("utf-8")), status_code=200)
        except urllib.error.HTTPError as error:
            detail = self._error_detail(error)
            if error.code == 401:
                return RuntimeReply(False, kind=FailureKind.PERMISSION, detail=detail,
                                    status_code=error.code)
            if error.code == 429:
                return RuntimeReply(False, kind=FailureKind.QUOTA_EXHAUSTED, detail=detail,
                                    status_code=error.code)
            if error.code >= 500:
                return RuntimeReply(False, kind=FailureKind.TRANSIENT, detail=detail,
                                    status_code=error.code)
            return RuntimeReply(False, kind=FailureKind.CONFIGURATION, detail=detail,
                                status_code=error.code)
        except (socket.timeout, TimeoutError):
            return RuntimeReply(False, kind=FailureKind.TRANSIENT, detail="ai runtime timed out")
        except urllib.error.URLError as error:
            reason = error.reason
            if isinstance(reason, (socket.timeout, TimeoutError)):
                return RuntimeReply(False, kind=FailureKind.TRANSIENT, detail="ai runtime timed out")
            if isinstance(reason, ConnectionRefusedError):
                return RuntimeReply(
                    False,
                    kind=FailureKind.CONFIGURATION,
                    detail="ai runtime is not listening",
                )
            return RuntimeReply(False, kind=FailureKind.UNKNOWN, detail=str(reason))
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            return RuntimeReply(
                False, kind=FailureKind.INVALID_OUTPUT, detail=f"ai runtime reply is not JSON: {error}"
            )
        except (OSError, http.client.HTTPException) as error:
            # A sidecar that closes the connection mid-reply, resets it, or sends a
            # short body is a transport failure like any other: the caller gets a
            # transient reply, never an exception it did not ask to handle.
            return RuntimeReply(
                False, kind=FailureKind.TRANSIENT, detail=f"ai runtime transport failed: {type(error).__name__}"
            )

    @staticmethod
    def _error_detail(error: urllib.error.HTTPError) -> str:
        try:
            body = json.loads(error.read().decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            return f"ai runtime returned HTTP {error.code}"
        detail = body.get("detail")
        return detail if isinstance(detail, str) else f"ai runtime returned HTTP {error.code}"

    @staticmethod
    def _reply(body: dict[str, Any], *, status_code: int | None = None) -> RuntimeReply:
        if not isinstance(body, dict):
            return RuntimeReply(
                False, kind=FailureKind.INVALID_OUTPUT, detail="ai runtime reply is not an object",
                status_code=status_code,
            )
        usage = body.get("usage")
        if not body.get("ok"):
            # A 200 carrying ok=false is the sidecar declining the request, so the
            # status travels with the reply and callers can tell it from an outage.
            return RuntimeReply(
                False,
                kind=_kind_from(body.get("kind")),
                detail=str(body.get("detail", "")),
                usage=usage if isinstance(usage, dict) else None,
                status_code=status_code,
            )
        return RuntimeReply(
            True,
            text=body.get("text") or "",
            value=body.get("value"),
            usage=usage if isinstance(usage, dict) else None,
            status_code=status_code,
        )
