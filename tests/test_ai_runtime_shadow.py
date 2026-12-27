"""AI_RUNTIME=shadow: the sidecar is observed, never trusted, never load-bearing."""
from __future__ import annotations

import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from openfooty_agents.providers import ai_runtime_shadow
from openfooty_agents.providers.ai_runtime import AiRuntimeClient
from openfooty_agents.providers.ai_runtime_shadow import (
    DIFFERS,
    IDENTICAL,
    MISCONFIGURED,
    REFUSED,
    UNAVAILABLE,
    UNSUPPORTED,
    ShadowConfig,
    observe,
)
from openfooty_agents.providers.routing import FailureKind

TOKEN = "t" * 24
PROMPT = "Summarise the failing check for the operator."


SIDECAR_PATH = "/v1/generate"


class _SidecarHandler(BaseHTTPRequestHandler):
    """A real loopback endpoint: the sidecar route and an OpenAI chat route.

    The shadow client posts to /v1/generate; the Python adapter posts to the
    chat-completions path of whatever base URL it was given. Serving both from one
    process lets a test drive a real provider call and a real shadow attempt at once.
    """

    reply: dict = {}
    status: int = 200
    completion: str = "python answer"
    received: list = []

    def do_POST(self):  # noqa: N802 - http.server API
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).received.append({
            "path": self.path,
            "authorization": self.headers.get("authorization"),
            "body": body,
        })
        if self.path.endswith(SIDECAR_PATH):
            payload, status = json.dumps(type(self).reply), type(self).status
        else:
            payload, status = json.dumps({
                "choices": [{"message": {"content": type(self).completion}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 11},
            }), 200
        raw = payload.encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):  # keep the test output clean
        return


class _Server:
    def __init__(self, reply: dict, status: int = 200, completion: str = "python answer") -> None:
        self.handler = type("_Handler", (_SidecarHandler,), {
            "reply": reply, "status": status, "received": [], "completion": completion,
        })
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_Server":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address
        return f"http://{host}:{port}"

    @property
    def received(self) -> list:
        return self.handler.received


def quiet(function, *args, **kwargs):
    """Run an observation that will print its record and swallow the output."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        result = function(*args, **kwargs)
    return result, buffer.getvalue()


def _environ(url: str, **extra: str) -> dict[str, str]:
    values = {"AI_RUNTIME": "shadow", "AI_RUNTIME_URL": url, "AI_RUNTIME_TOKEN": TOKEN}
    values.update(extra)
    return values


class DisabledByDefaultTests(unittest.TestCase):
    def test_the_default_mode_sends_nothing(self) -> None:
        with _Server({"ok": True, "text": "x"}) as server:
            with patch.dict(os.environ, {"AI_RUNTIME_URL": server.url}, clear=True):
                record = quiet(observe, provider="nvidia", model="m", prompt=PROMPT, python_text="x")[0]
            self.assertIsNone(record)
            self.assertEqual(server.received, [])

    def test_only_the_shadow_value_enables_it(self) -> None:
        for value in ("python", "sidecar", "", "SHADOWING"):
            with self.subTest(value=value):
                self.assertFalse(ai_runtime_shadow.enabled({"AI_RUNTIME": value}))
        self.assertTrue(ai_runtime_shadow.enabled({"AI_RUNTIME": "shadow"}))
        self.assertTrue(ai_runtime_shadow.enabled({"AI_RUNTIME": " Shadow "}))


class ParityTests(unittest.TestCase):
    def test_identical_output_is_recorded_as_identical(self) -> None:
        with _Server({"ok": True, "text": "same answer", "usage": {"total": 7}}) as server:
            with tempfile.TemporaryDirectory() as directory:
                log = Path(directory) / "parity.jsonl"
                record = observe(
                    provider="nvidia", model="nvidia/model", prompt=PROMPT,
                    python_text="same answer", environ=_environ(server.url, OPENFOOTY_AI_RUNTIME_PARITY_LOG=str(log)),
                )
                self.assertEqual(record["parity"], IDENTICAL)
                line = json.loads(log.read_text(encoding="utf-8").strip())
        self.assertEqual(line["parity"], IDENTICAL)
        self.assertEqual(line["sidecar"]["chars"], len("same answer"))
        self.assertEqual(server.received[0]["body"]["provider"], "nvidia")
        self.assertEqual(server.received[0]["body"]["mode"], "text")
        self.assertEqual(server.received[0]["authorization"], f"Bearer {TOKEN}")

    def test_a_different_completion_is_recorded_without_copying_either_text(self) -> None:
        with _Server({"ok": True, "text": "a different answer"}) as server:
            with tempfile.TemporaryDirectory() as directory:
                log = Path(directory) / "parity.jsonl"
                observe(
                    provider="gemini", model="gemini/x", prompt=PROMPT,
                    python_text="same answer",
                    environ=_environ(server.url, OPENFOOTY_AI_RUNTIME_PARITY_LOG=str(log)),
                )
                raw = log.read_text(encoding="utf-8")
        record = json.loads(raw)
        self.assertEqual(record["parity"], DIFFERS)
        self.assertFalse(record["sidecar"]["identical"])
        self.assertNotIn("a different answer", raw)
        self.assertNotIn("same answer", raw)
        self.assertNotIn(TOKEN, raw)
        self.assertNotIn(PROMPT, raw)

    def test_the_python_provider_name_is_translated_to_the_sidecar_route(self) -> None:
        with _Server({"ok": True, "text": "t"}) as server:
            observe(
                provider="cloudflare", model="@cf/model", prompt=PROMPT, python_text="t",
                environ=_environ(server.url),
            )
        self.assertEqual(server.received[0]["body"]["provider"], "workers-ai")

    def test_an_unknown_provider_is_recorded_and_never_sent(self) -> None:
        with _Server({"ok": True, "text": "t"}) as server:
            record = quiet(
                observe, provider="mystery", model="m", prompt=PROMPT, python_text="t",
                environ=_environ(server.url),
            )[0]
            self.assertEqual(server.received, [])
        self.assertEqual(record["parity"], UNSUPPORTED)

    def test_object_mode_passes_the_schema_through(self) -> None:
        schema = {"type": "object", "properties": {"verdict": {"type": "string"}}}
        with _Server({"ok": True, "value": {"verdict": "ok"}}) as server:
            quiet(
                observe, provider="gemini", model="gemini/x", prompt=PROMPT,
                python_text="", schema=schema, environ=_environ(server.url),
            )
        self.assertEqual(server.received[0]["body"]["mode"], "object")
        self.assertEqual(server.received[0]["body"]["schema"], schema)


class FailureTests(unittest.TestCase):
    def test_a_refusal_is_recorded_as_refused(self) -> None:
        with _Server({"ok": False, "kind": "permission", "detail": "zero cost not confirmed"}, status=403) as server:
            with tempfile.TemporaryDirectory() as directory:
                log = Path(directory) / "parity.jsonl"
                observe(
                    provider="gemini", model="m", prompt=PROMPT, python_text="t",
                    environ=_environ(server.url, OPENFOOTY_AI_RUNTIME_PARITY_LOG=str(log)),
                )
                record = json.loads(log.read_text(encoding="utf-8"))
        self.assertEqual(record["parity"], REFUSED)
        self.assertFalse(record["sidecar"]["ok"])
        self.assertIn("zero cost", record["sidecar"]["detail"])

    def test_an_unreachable_sidecar_does_not_raise(self) -> None:
        record = quiet(
            observe, provider="gemini", model="m", prompt=PROMPT, python_text="t",
            environ=_environ("http://127.0.0.1:9"),
        )[0]
        self.assertEqual(record["parity"], UNAVAILABLE)
        self.assertFalse(record["sidecar"]["ok"])

    def test_a_remote_url_is_refused_instead_of_being_contacted(self) -> None:
        record = quiet(
            observe, provider="gemini", model="m", prompt=PROMPT, python_text="t",
            environ=_environ("http://sidecar.example.com:8791"),
        )[0]
        self.assertEqual(record["parity"], MISCONFIGURED)

    def test_a_short_token_is_refused_before_any_request(self) -> None:
        with _Server({"ok": True, "text": "t"}) as server:
            record = quiet(
                observe, provider="gemini", model="m", prompt=PROMPT, python_text="t",
                environ={"AI_RUNTIME": "shadow", "AI_RUNTIME_URL": server.url,
                         "AI_RUNTIME_TOKEN": "short"},
            )[0]
            self.assertEqual(server.received, [])
        self.assertEqual(record["parity"], MISCONFIGURED)

    def test_a_malformed_timeout_falls_back_to_the_default(self) -> None:
        config = ShadowConfig.from_environ({"AI_RUNTIME_SHADOW_TIMEOUT_SECONDS": "soon"})
        self.assertEqual(config.timeout_seconds, ai_runtime_shadow.DEFAULT_TIMEOUT_SECONDS)
        self.assertEqual(ShadowConfig.from_environ({}).url, ai_runtime_shadow.DEFAULT_URL)

    def test_an_unwritable_log_falls_back_to_stdout(self) -> None:
        buffer = io.StringIO()
        with _Server({"ok": True, "text": "t"}) as server:
            with contextlib.redirect_stdout(buffer):
                observe(
                    provider="gemini", model="m", prompt=PROMPT, python_text="t",
                    environ=_environ(server.url, OPENFOOTY_AI_RUNTIME_PARITY_LOG="/proc/nope/parity.jsonl"),
                )
        self.assertEqual(json.loads(buffer.getvalue().strip())["parity"], IDENTICAL)


    def test_a_refusal_inside_a_200_is_recorded_as_refused(self) -> None:
        """The sidecar answering ok=false is a decision, not an outage."""
        with _Server({"ok": False, "kind": "permission", "detail": "model refused"}) as server:
            record = quiet(
                observe, provider="gemini", model="m", prompt=PROMPT, python_text="t",
                environ=_environ(server.url),
            )[0]
        self.assertEqual(record["parity"], REFUSED)
        self.assertEqual(record["sidecar"]["status_code"], 200)

    def test_a_server_error_is_recorded_as_unavailable(self) -> None:
        with _Server({"ok": False, "kind": "transient", "detail": "provider down"}, status=503) as server:
            record = quiet(
                observe, provider="gemini", model="m", prompt=PROMPT, python_text="t",
                environ=_environ(server.url),
            )[0]
        self.assertEqual(record["parity"], UNAVAILABLE)

    def test_the_token_budget_reaches_the_replay(self) -> None:
        with _Server({"ok": True, "text": "t"}) as server:
            quiet(
                observe, provider="gemini", model="m", prompt=PROMPT, python_text="t",
                max_output_tokens=512, environ=_environ(server.url),
            )
        self.assertEqual(server.received[0]["body"]["max_output_tokens"], 512)

    def test_a_client_that_raises_is_recorded_and_swallowed(self) -> None:
        class _Exploding:
            def generate(self, **kwargs):
                raise RuntimeError("boom, with detail that must not leak")

        record = quiet(
            observe, provider="gemini", model="m", prompt=PROMPT, python_text="t",
            environ={"AI_RUNTIME": "shadow"}, client=_Exploding(),
        )[0]
        self.assertEqual(record["parity"], UNAVAILABLE)
        self.assertEqual(record["sidecar"]["detail"], "RuntimeError")
        self.assertNotIn("boom", json.dumps(record))

class ClientAndHookTests(unittest.TestCase):
    def test_the_hook_is_wired_into_the_fallback_funnel(self) -> None:
        """A real provider call must leave a shadow record when the mode is on."""
        from openfooty_agents.providers import http_adapters

        with _Server({"ok": True, "text": "python answer"}) as server:
            with tempfile.TemporaryDirectory() as directory:
                log = Path(directory) / "parity.jsonl"
                environments = _environ(server.url, OPENFOOTY_AI_RUNTIME_PARITY_LOG=str(log))
                environments.update({
                    "AI_GATEWAY_BASE_URL": server.url,
                    "AI_GATEWAY_MODEL": "owner/free-model",
                    "AI_GATEWAY_FREE_MODELS": "owner/free-model",
                    "AI_GATEWAY_ZERO_COST_CONFIRMED": "true",
                })
                with patch.dict(os.environ, environments, clear=True):
                    response = http_adapters.generate_with_fallback(("ai_gateway",), PROMPT)
                self.assertEqual(response.text, "python answer")
                self.assertTrue(log.exists(), "shadow record was not written")
                record = json.loads(log.read_text(encoding="utf-8").strip().splitlines()[-1])

        paths = [entry["path"] for entry in server.received]
        self.assertTrue(any(path.endswith(SIDECAR_PATH) for path in paths), paths)
        self.assertEqual(record["event"], "ai_runtime_shadow")
        self.assertEqual(record["provider"], "ai_gateway")
        self.assertEqual(record["sidecar_provider"], "ai-gateway")
        self.assertEqual(record["parity"], IDENTICAL)

    def test_the_cycle_still_completes_when_the_sidecar_dies_mid_run(self) -> None:
        from openfooty_agents.providers import http_adapters

        with _Server({"ok": True, "text": "unused"}) as server:
            environments = _environ("http://127.0.0.1:9")
            environments.update({
                "AI_GATEWAY_BASE_URL": server.url,
                "AI_GATEWAY_MODEL": "owner/free-model",
                "AI_GATEWAY_FREE_MODELS": "owner/free-model",
                "AI_GATEWAY_ZERO_COST_CONFIRMED": "true",
            })
            with patch.dict(os.environ, environments, clear=True):
                buffer = io.StringIO()
                with contextlib.redirect_stdout(buffer):
                    response = http_adapters.generate_with_fallback(("ai_gateway",), PROMPT)
        self.assertEqual(response.text, "python answer")
        record = json.loads(buffer.getvalue().strip().splitlines()[-1])
        self.assertEqual(record["parity"], UNAVAILABLE)

    def test_a_sidecar_that_is_killed_still_leaves_the_python_answer_intact(self) -> None:
        client = AiRuntimeClient("http://127.0.0.1:9", TOKEN, timeout_seconds=1.0)
        record = quiet(
            observe, provider="gemini", model="m", prompt=PROMPT, python_text="kept",
            environ={"AI_RUNTIME": "shadow"}, client=client,
        )[0]
        self.assertEqual(record["parity"], UNAVAILABLE)
        self.assertEqual(record["python"]["chars"], len("kept"))
        self.assertNotIn("kept", json.dumps(record))

    def test_kind_mapping_covers_quota_and_transient(self) -> None:
        from openfooty_agents.providers.ai_runtime import RuntimeReply

        quota = ai_runtime_shadow.compare_reply("x", RuntimeReply(False, kind=FailureKind.QUOTA_EXHAUSTED, detail="429"))
        self.assertEqual(quota["kind"], "quota_exhausted")
        transient = ai_runtime_shadow.compare_reply("x", RuntimeReply(False, kind=FailureKind.TRANSIENT, detail="5xx"))
        self.assertEqual(transient["kind"], "transient")


if __name__ == "__main__":
    unittest.main()
