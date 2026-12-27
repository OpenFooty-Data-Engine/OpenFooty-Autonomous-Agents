"""The client is exercised against a real HTTP server, not a patched transport."""
from __future__ import annotations

import json
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from openfooty_agents.providers.ai_runtime import AiRuntimeClient, RuntimeReply
from openfooty_agents.providers.routing import FailureKind

TOKEN = "client-test-token-0123456789"


class _Stub(BaseHTTPRequestHandler):
    """Canned sidecar: records the request, replies with whatever the test queued."""

    status = 200
    body: dict = {}
    seen: list = []

    def do_POST(self):  # noqa: N802 - http.server API
        length = int(self.headers.get("content-length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        type(self).seen.append(
            {
                "path": self.path,
                "authorization": self.headers.get("authorization"),
                "content_type": self.headers.get("content-type"),
                "payload": json.loads(raw) if raw else None,
            }
        )
        encoded = json.dumps(type(self).body).encode("utf-8")
        self.send_response(type(self).status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *args):  # keep the test output clean
        return


class AiRuntimeClientTests(unittest.TestCase):
    def setUp(self):
        _Stub.status = 200
        _Stub.body = {}
        _Stub.seen = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.client = AiRuntimeClient(self.base, TOKEN, timeout_seconds=5)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def test_text_reply_carries_text_and_usage(self):
        _Stub.body = {
            "ok": True,
            "mode": "text",
            "text": "answer",
            "usage": {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6},
        }
        reply = self.client.generate(provider="gemini", model="gemini-3.5-flash-lite", prompt="hi")
        self.assertTrue(reply.ok)
        self.assertEqual(reply.text, "answer")
        self.assertEqual(reply.usage["total_tokens"], 6)
        self.assertEqual(_Stub.seen[0]["path"], "/v1/generate")
        self.assertEqual(_Stub.seen[0]["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(_Stub.seen[0]["payload"]["mode"], "text")

    def test_a_schema_switches_the_sidecar_into_object_mode(self):
        _Stub.body = {"ok": True, "mode": "object", "value": {"decision": "approved"}}
        schema = {"type": "object", "properties": {"decision": {"type": "string"}}}
        reply = self.client.generate(
            provider="workers-ai", model="@cf/google/gemma-4-26b-a4b-it", prompt="review", schema=schema
        )
        self.assertTrue(reply.ok)
        self.assertEqual(reply.value, {"decision": "approved"})
        self.assertEqual(_Stub.seen[0]["payload"]["mode"], "object")
        self.assertEqual(_Stub.seen[0]["payload"]["schema"], schema)

    def test_a_provider_failure_keeps_its_kind_for_the_caller_to_route(self):
        _Stub.body = {"ok": False, "kind": "quota_exhausted", "detail": "daily quota"}
        reply = self.client.generate(provider="gemini", model="m", prompt="hi")
        self.assertFalse(reply.ok)
        self.assertEqual(reply.kind, FailureKind.QUOTA_EXHAUSTED)
        self.assertEqual(reply.detail, "daily quota")

    def test_an_unknown_failure_kind_degrades_to_unknown(self):
        _Stub.body = {"ok": False, "kind": "invented", "detail": "?"}
        reply = self.client.generate(provider="gemini", model="m", prompt="hi")
        self.assertEqual(reply.kind, FailureKind.UNKNOWN)

    def test_a_rejected_token_is_a_permission_failure(self):
        _Stub.status = 401
        _Stub.body = {"ok": False, "kind": "permission", "detail": "wrong bearer token"}
        reply = self.client.generate(provider="gemini", model="m", prompt="hi")
        self.assertEqual(reply.kind, FailureKind.PERMISSION)
        self.assertIn("bearer", reply.detail)

    def test_an_unconfirmed_zero_cost_flag_reads_as_configuration(self):
        _Stub.status = 403
        _Stub.body = {"ok": False, "kind": "configuration", "detail": "ZERO_COST_CONFIRMED is not true"}
        reply = self.client.generate(provider="gemini", model="m", prompt="hi")
        self.assertEqual(reply.kind, FailureKind.CONFIGURATION)
        self.assertIn("ZERO_COST", reply.detail)

    def test_a_200_that_says_not_ok_carries_its_status(self):
        """A refusal inside a 200 is an answer, so it must not look like an outage."""
        _Stub.body = {"ok": False, "kind": "permission", "detail": "model filtered the request"}
        reply = self.client.generate(provider="gemini", model="m", prompt="hi")
        self.assertFalse(reply.ok)
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.kind, FailureKind.PERMISSION)

    def test_a_connection_dropped_mid_reply_is_transient_and_does_not_raise(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)

        def accept_and_drop():
            connection, _ = listener.accept()
            # Read the request line then close without sending a status line.
            connection.recv(4096)
            connection.close()

        thread = threading.Thread(target=accept_and_drop, daemon=True)
        thread.start()
        client = AiRuntimeClient(f"http://127.0.0.1:{listener.getsockname()[1]}", TOKEN, timeout_seconds=5)
        try:
            reply = client.generate(provider="gemini", model="m", prompt="hi")
        finally:
            listener.close()
            thread.join(timeout=5)
        self.assertFalse(reply.ok)
        self.assertEqual(reply.kind, FailureKind.TRANSIENT)
        self.assertIsNone(reply.status_code)
        self.assertIn("transport", reply.detail)

    def test_a_server_error_is_transient(self):
        _Stub.status = 503
        _Stub.body = {"ok": False, "kind": "transient", "detail": "unavailable"}
        reply = self.client.generate(provider="gemini", model="m", prompt="hi")
        self.assertEqual(reply.kind, FailureKind.TRANSIENT)

    def test_a_dead_sidecar_is_configuration_not_a_retry_loop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        reply = self.client.generate(provider="gemini", model="m", prompt="hi")
        self.assertFalse(reply.ok)
        self.assertEqual(reply.kind, FailureKind.CONFIGURATION)
        self.assertIn("not listening", reply.detail)

    def test_a_non_loopback_url_is_refused_unless_deliberately_allowed(self):
        with self.assertRaises(ValueError):
            AiRuntimeClient("https://ai.example.com", TOKEN)
        AiRuntimeClient("https://ai.example.com", TOKEN, allow_remote=True)

    def test_a_short_token_is_refused(self):
        with self.assertRaises(ValueError):
            AiRuntimeClient(self.base, "short")

    def test_a_non_http_url_is_refused(self):
        with self.assertRaises(ValueError):
            AiRuntimeClient("file:///tmp/socket", TOKEN)


class AiRuntimeReplyShapeTests(unittest.TestCase):
    def test_a_failed_reply_defaults_to_empty_detail(self):
        reply = AiRuntimeClient._reply({"ok": False, "kind": "transient"})
        self.assertFalse(reply.ok)
        self.assertEqual(reply.detail, "")
        self.assertIsNone(reply.usage)

    def test_a_reply_that_is_not_an_object_is_invalid_output(self):
        reply = AiRuntimeClient._reply(["not", "an", "object"])
        self.assertEqual(reply.kind, FailureKind.INVALID_OUTPUT)


if __name__ == "__main__":
    unittest.main()
