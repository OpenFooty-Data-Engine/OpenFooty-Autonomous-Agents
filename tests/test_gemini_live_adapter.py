from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest

from openfooty_agents.providers.live_api import generate_live_text
from openfooty_agents.providers.http_adapters import ProviderError
from openfooty_agents.providers.routing import FailureKind


FREE_ENV = {
    "GEMINI_API_KEY": "test-key",
    "GEMINI_ZERO_COST_CONFIRMED": "true",
    "GEMINI_FREE_MODELS": (
        "gemini-4-live,gemini-3.8-live-extended-thinking,gemini-3.8-live"
    ),
}


class FakeSession:
    def __init__(self, responses):
        self.responses = responses
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def send_realtime_input(self, **kwargs):
        self.sent.append(kwargs)

    async def receive(self):
        for response in self.responses:
            yield response


class FakeLive:
    def __init__(self, session):
        self.session = session
        self.kwargs = None

    def connect(self, **kwargs):
        self.kwargs = kwargs
        return self.session


class FakeClient:
    def __init__(self, session):
        self.aio = SimpleNamespace(live=FakeLive(session))


class FakeLedger:
    def __init__(self):
        self.daily = []
        self.temporary = []

    def unavailable_until(self, model, now=None):
        return None

    def mark_daily_exhausted(self, model):
        self.daily.append(model)

    def mark_temporarily_unavailable(self, model, retry_after_seconds=60):
        self.temporary.append((model, retry_after_seconds))


class GeminiLiveAdapterTests(unittest.TestCase):
    def test_reviewer_workflow_installs_and_verifies_live_sdk(self):
        root = Path(__file__).resolve().parents[1]
        requirements = (root / "requirements-live.txt").read_text()
        workflow = (root / ".github/workflows/independent-review-dispatch.yml").read_text()
        self.assertIn("google-genai", requirements)
        self.assertIn("pip install --disable-pip-version-check -r requirements-live.txt", workflow)
        self.assertIn("from google import genai", workflow)
        self.assertIn("Gemini Live SDK import verified", workflow)

    def test_sends_text_and_collects_text_from_live_session(self):
        session = FakeSession([
            SimpleNamespace(server_content=SimpleNamespace(
                model_turn=SimpleNamespace(parts=[
                    SimpleNamespace(text="Hello "),
                    SimpleNamespace(text="from Live"),
                ]),
                turn_complete=True,
            ))
        ])
        client = FakeClient(session)
        result = asyncio.run(generate_live_text(
            "Summarize current status",
            client=client,
            environ=FREE_ENV,
        ))
        self.assertEqual(result.model, "gemini-4-live")
        self.assertEqual(result.text, "Hello from Live")
        self.assertEqual(session.sent, [{"text": "Summarize current status"}])
        self.assertEqual(client.aio.live.kwargs["config"]["response_modalities"], ["TEXT"])

    def test_rejects_live_model_not_in_owner_allowlist(self):
        with self.assertRaises(ProviderError) as caught:
            asyncio.run(generate_live_text(
                "hello", model="gemini-3.8-live",
                environ={**FREE_ENV, "GEMINI_FREE_MODELS": "gemini-3.8-flash"},
            ))
        self.assertEqual(caught.exception.kind, FailureKind.CONFIGURATION)

    def test_rejects_unknown_live_identifier(self):
        with self.assertRaises(ProviderError) as caught:
            asyncio.run(generate_live_text(
                "hello", model="gemini-4-live-preview",
                environ=FREE_ENV,
            ))
        self.assertEqual(caught.exception.kind, FailureKind.CONFIGURATION)

    def test_requires_zero_cost_attestation(self):
        with self.assertRaises(ProviderError) as caught:
            asyncio.run(generate_live_text(
                "hello", client=FakeClient(FakeSession([])),
                environ={**FREE_ENV, "GEMINI_ZERO_COST_CONFIRMED": "false"},
            ))
        self.assertEqual(caught.exception.kind, FailureKind.CONFIGURATION)

    def test_maps_rate_limit_to_quota_exhausted_without_leaking_error(self):
        class FailingSession(FakeSession):
            async def receive(self):
                raise RuntimeError("429 quota; secret=must-not-leak")
                yield
        client = FakeClient(FailingSession([]))
        with self.assertRaises(ProviderError) as caught:
            asyncio.run(generate_live_text("hello", client=client, environ=FREE_ENV))
        self.assertEqual(caught.exception.kind, FailureKind.TRANSIENT)

    def test_maps_status_429_to_quota_exhausted(self):
        class RateLimitedSession(FakeSession):
            async def receive(self):
                error = RuntimeError("provider limit")
                error.status_code = 429
                raise error
                yield
        client = FakeClient(RateLimitedSession([]))
        with self.assertRaises(ProviderError) as caught:
            asyncio.run(generate_live_text("hello", client=client, environ=FREE_ENV))
        self.assertEqual(caught.exception.kind, FailureKind.QUOTA_EXHAUSTED)

    def test_persists_live_model_daily_quota_cooldown(self):
        class RateLimitedSession(FakeSession):
            async def receive(self):
                error = RuntimeError("provider limit")
                error.status_code = 429
                raise error
                yield
        ledger = FakeLedger()
        with self.assertRaises(ProviderError) as caught:
            asyncio.run(generate_live_text(
                "hello", client=FakeClient(RateLimitedSession([])),
                environ=FREE_ENV, ledger=ledger,
            ))
        self.assertEqual(caught.exception.kind, FailureKind.QUOTA_EXHAUSTED)
        self.assertEqual(ledger.daily, ["gemini-4-live"])

    def test_persists_live_model_transient_cooldown(self):
        class UnavailableSession(FakeSession):
            async def receive(self):
                error = RuntimeError("temporary unavailable")
                error.status_code = 503
                raise error
                yield
        ledger = FakeLedger()
        with self.assertRaises(ProviderError) as caught:
            asyncio.run(generate_live_text(
                "hello", client=FakeClient(UnavailableSession([])),
                environ=FREE_ENV, ledger=ledger,
            ))
        self.assertEqual(caught.exception.kind, FailureKind.TRANSIENT)
        self.assertEqual(ledger.temporary, [("gemini-4-live", 60)])

    def test_empty_response_is_rejected(self):
        session = FakeSession([
            SimpleNamespace(server_content=SimpleNamespace(
                model_turn=SimpleNamespace(parts=[]),
                turn_complete=True,
            ))
        ])
        with self.assertRaises(ProviderError) as caught:
            asyncio.run(generate_live_text(
                "hello", client=FakeClient(session), environ=FREE_ENV,
            ))
        self.assertEqual(caught.exception.kind, FailureKind.INVALID_OUTPUT)


if __name__ == "__main__":
    unittest.main()


class FakeContentSession(FakeSession):
    def __init__(self, responses):
        super().__init__(responses)
        self.content_sent = []

    async def send_client_content(self, **kwargs):
        self.content_sent.append(kwargs)


class GeminiLiveContentApiTests(unittest.TestCase):
    def test_prefers_send_client_content_when_available(self):
        session = FakeContentSession([
            SimpleNamespace(server_content=SimpleNamespace(
                model_turn=SimpleNamespace(parts=[SimpleNamespace(text="{}")]),
                turn_complete=True,
            ))
        ])
        result = asyncio.run(generate_live_text(
            "hello", client=FakeClient(session), environ=FREE_ENV,
        ))
        self.assertEqual(result.text, "{}")
        self.assertEqual(session.sent, [])
        self.assertEqual(session.content_sent, [{
            "turns": [{"role": "user", "parts": [{"text": "hello"}]}],
            "turn_complete": True,
        }])
