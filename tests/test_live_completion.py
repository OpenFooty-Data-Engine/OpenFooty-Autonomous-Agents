import asyncio
import json
import unittest

from openfooty_agents.providers.gemini_model_router import LIVE_MODELS, TASK_MODEL_ORDER
from openfooty_agents.providers.http_adapters import ProviderError
from openfooty_agents.providers.live_api import generate_live_text
from openfooty_agents.providers.routing import FailureKind

_ENV = {"GEMINI_ZERO_COST_CONFIRMED": "true", "GEMINI_FREE_MODELS": "gemini-4-live"}


class _Part:
    def __init__(self, text):
        self.text = text


class _Turn:
    def __init__(self, text):
        self.parts = [_Part(text)]


class _ServerContent:
    def __init__(self, text):
        self.model_turn = _Turn(text)
        self.turn_complete = True


class _Response:
    def __init__(self, text):
        self.server_content = _ServerContent(text)


class _Session:
    def __init__(self, turns):
        self.turns = list(turns)
        self.sent = []
        self.index = 0

    async def send_realtime_input(self, text):
        self.sent.append(text)

    def receive(self):
        if self.index >= len(self.turns):
            raise AssertionError("unexpected extra receive() call")
        turn = self.turns[self.index]
        self.index += 1

        async def gen():
            if isinstance(turn, BaseException):
                raise turn
            yield _Response(turn)

        return gen()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _Live:
    def __init__(self, session):
        self.session = session
        self.configs = []

    def connect(self, *, model, config):
        self.configs.append((model, config))
        return self.session


class _Aio:
    def __init__(self, live):
        self.live = live


class _Client:
    def __init__(self, session):
        self.live = _Live(session)
        self.aio = _Aio(self.live)


class _Ledger:
    def __init__(self):
        self.events = []

    def unavailable_until(self, model):
        return None

    def mark_temporarily_unavailable(self, model, seconds):
        self.events.append(("temp", model, seconds))

    def mark_daily_exhausted(self, model):
        self.events.append(("daily", model))


class _HttpError(Exception):
    def __init__(self, status_code):
        self.status_code = status_code


def _run(turns, **kwargs):
    session = _Session(turns)
    client = _Client(session)
    ledger = kwargs.pop("ledger", _Ledger())
    return asyncio.run(generate_live_text(
        "prompt", model="gemini-4-live", client=client, environ=_ENV,
        ledger=ledger, **kwargs,
    )), session, client, ledger


class LiveCompletionTests(unittest.TestCase):
    def test_grounding_config_and_valid_json(self):
        response, session, client, _ = _run(
            ['{"proposed_value": "x"}'], grounding=True,
            validate=lambda text: json.loads(text),
        )
        self.assertEqual(response.text, '{"proposed_value": "x"}')
        self.assertEqual(client.live.configs[0][1]["tools"], [{"google_search": {}}])
        self.assertEqual(len(session.sent), 1)

    def test_without_grounding_there_is_no_tools_block(self):
        _, _, client, _ = _run(['{"ok": true}'], grounding=False)
        self.assertNotIn("tools", client.live.configs[0][1])

    def test_malformed_json_gets_exactly_one_corrective_retry(self):
        response, session, _, _ = _run(
            ["not json", '{"ok": true}'],
            validate=lambda text: json.loads(text),
        )
        self.assertEqual(response.text, '{"ok": true}')
        self.assertEqual(len(session.sent), 2)
        self.assertIn("CORRECTIVE FORMAT RETRY", session.sent[1])

    def test_malformed_twice_fails_closed(self):
        with self.assertRaises(ProviderError) as raised:
            _run(["not json", "still not json"], validate=lambda text: json.loads(text))
        self.assertEqual(raised.exception.kind, FailureKind.INVALID_OUTPUT)

    def test_refusal_is_not_retried(self):
        def validate(text):
            raise ValueError("safety refusal")

        with self.assertRaises(ProviderError) as raised:
            _run(["I cannot help with that"], validate=validate)
        self.assertEqual(raised.exception.kind, FailureKind.INVALID_OUTPUT)

    def test_refusal_text_is_rejected_without_a_retry(self):
        with self.assertRaises(ProviderError) as raised:
            _run(["I cannot assist with that request"], validate=lambda text: None)
        self.assertEqual(raised.exception.kind, FailureKind.INVALID_OUTPUT)

    def test_valid_json_containing_safety_word_is_not_a_refusal(self):
        payload = '{"evidence": "the safety certificate confirms the venue"}'
        response, session, _, _ = _run(
            [payload],
            validate=lambda text: json.loads(text),
        )
        self.assertEqual(response.text, payload)
        self.assertEqual(len(session.sent), 1)

    def test_timeout_fails_closed_and_cools_down(self):
        ledger = _Ledger()
        with self.assertRaises(ProviderError) as raised:
            _run([asyncio.TimeoutError()], ledger=ledger)
        self.assertEqual(raised.exception.kind, FailureKind.TRANSIENT)
        self.assertEqual(ledger.events, [("temp", "gemini-4-live", 60)])

    def test_429_fails_closed_with_a_daily_quota_cooldown(self):
        ledger = _Ledger()
        with self.assertRaises(ProviderError) as raised:
            _run([_HttpError(429)], ledger=ledger)
        self.assertEqual(raised.exception.kind, FailureKind.QUOTA_EXHAUSTED)
        self.assertEqual(ledger.events, [("daily", "gemini-4-live")])

    def test_empty_response_fails_closed(self):
        with self.assertRaises(ProviderError) as raised:
            _run([""])
        self.assertEqual(raised.exception.kind, FailureKind.INVALID_OUTPUT)

    def test_unapproved_live_model_is_rejected(self):
        session = _Session([])
        client = _Client(session)
        with self.assertRaises(ProviderError):
            asyncio.run(generate_live_text(
                "prompt", model="gemini-3.5-live", client=client,
                environ=_ENV, ledger=_Ledger(),
            ))

    def test_live_models_never_appear_in_the_scheduled_completion_route(self):
        self.assertFalse(set(TASK_MODEL_ORDER["completion_investigation"]) & LIVE_MODELS)


if __name__ == "__main__":
    unittest.main()
