"""OpenHands runs one bounded task; its reply is a proposal, never an approval."""
from __future__ import annotations

import hashlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from openfooty_agents.contracts.role_contract import Role
from openfooty_agents.providers import openhands
from openfooty_agents.providers.openhands import (
    DEFAULT_BASE_URL,
    OpenHandsConfig,
    ProviderError,
    last_assistant_text,
    load_config,
    probe,
    run_task,
    start_task,
    wait_for_conversation,
    wait_for_reply,
    wait_for_start_task,
)
from openfooty_agents.providers.readiness import inspect_provider_readiness
from openfooty_agents.providers.role_routing import providers_for_role
from openfooty_agents.providers.routing import FailureKind

ROOT = Path(__file__).resolve().parents[1]
ATTESTED = {
    "OPENHANDS_API_KEY": "not-a-real-credential",
    "OPENHANDS_ZERO_COST_CONFIRMED": "true",
}


def _config(**overrides) -> OpenHandsConfig:
    values = {
        "api_key": "not-a-real-credential",
        "base_url": DEFAULT_BASE_URL,
        "timeout_seconds": 5,
        "poll_interval_seconds": 0.0,
        "max_polls": 5,
    }
    values.update(overrides)
    return OpenHandsConfig(**values)


class _Transport:
    """Scripted stand-in for the request seam; records every call."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def __call__(self, method, url, config, payload=None):
        self.calls.append({"method": method, "url": url, "payload": payload})
        if not self.responses:
            raise AssertionError(f"unexpected request: {method} {url}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class _FakeResponse:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class ConfigurationTests(unittest.TestCase):
    def test_key_and_owner_attestation_are_both_required(self):
        for values in ({}, {"OPENHANDS_API_KEY": "not-a-real-credential"},
                       {"OPENHANDS_ZERO_COST_CONFIRMED": "true"}):
            with self.assertRaises(ProviderError) as caught:
                load_config(values)
            self.assertEqual(caught.exception.kind, FailureKind.CONFIGURATION)

    def test_attested_key_uses_the_pinned_cloud_endpoint(self):
        config = load_config(ATTESTED)
        self.assertEqual(config.base_url, DEFAULT_BASE_URL)
        self.assertEqual(config.api_key, "not-a-real-credential")

    def test_self_hosted_base_url_needs_its_own_attestation_and_tls(self):
        with self.assertRaises(ProviderError):
            load_config(dict(ATTESTED, OPENHANDS_BASE_URL="https://agents.example.test"))
        with self.assertRaises(ProviderError):
            load_config(dict(
                ATTESTED,
                OPENHANDS_BASE_URL="http://agents.example.test",
                OPENHANDS_SELF_HOSTED_CONFIRMED="true",
            ))
        config = load_config(dict(
            ATTESTED,
            OPENHANDS_BASE_URL="https://agents.example.test/",
            OPENHANDS_SELF_HOSTED_CONFIRMED="true",
        ))
        self.assertEqual(config.base_url, "https://agents.example.test")

    def test_readiness_reports_openhands_without_leaking_the_key(self):
        unconfigured = inspect_provider_readiness({})
        self.assertFalse(unconfigured["providers"]["openhands"]["ready"])
        self.assertIn(
            "OPENHANDS_ZERO_COST_CONFIRMED",
            unconfigured["providers"]["openhands"]["missing_or_unconfirmed"],
        )
        unconfirmed = inspect_provider_readiness({**ATTESTED, "OPENHANDS_ZERO_COST_CONFIRMED": "yes"})
        self.assertFalse(unconfirmed["providers"]["openhands"]["ready"])
        self.assertIn(
            "OPENHANDS_ZERO_COST_CONFIRMED",
            unconfirmed["providers"]["openhands"]["missing_or_unconfirmed"],
        )
        configured = inspect_provider_readiness(ATTESTED)
        self.assertTrue(configured["providers"]["openhands"]["ready"])
        self.assertNotIn("not-a-real-credential", json.dumps(configured))

    def test_manifest_entry_matches_the_runtime_requirements(self):
        manifest = json.loads((ROOT / "config" / "provider_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(
            manifest["openhands"]["required"],
            ["OPENHANDS_API_KEY", "OPENHANDS_ZERO_COST_CONFIRMED"],
        )
        self.assertFalse(manifest["openhands"]["keyless"])

    def test_roster_registers_openhands_disabled_and_outside_the_review_lanes(self):
        roster = json.loads((ROOT / "config" / "agent_roster.json").read_text(encoding="utf-8"))
        provider = roster["providers"]["openhands"]
        self.assertFalse(provider["enabled"])
        self.assertFalse(provider["free_tier_candidate"])
        self.assertTrue(provider["agent_runtime"])
        for role in Role:
            self.assertNotIn("openhands", providers_for_role(role), role.value)


class RequestTests(unittest.TestCase):
    def test_get_carries_bearer_auth_and_no_body(self):
        sent = {}

        def fake_urlopen(request, timeout):
            sent["request"] = request
            return _FakeResponse({"items": []})

        with patch("openfooty_agents.providers.http_adapters.urlopen", side_effect=fake_urlopen):
            result = openhands._request_json(
                "GET", "https://app.all-hands.dev/api/v1/app-conversations", _config(),
            )
        self.assertEqual(result, {"items": []})
        self.assertEqual(sent["request"].get_method(), "GET")
        self.assertIsNone(sent["request"].data)
        self.assertEqual(sent["request"].get_header("Authorization"), "Bearer not-a-real-credential")

    def test_post_sends_the_json_payload(self):
        sent = {}

        def fake_urlopen(request, timeout):
            sent["request"] = request
            return _FakeResponse({"id": "conversation"})

        with patch("openfooty_agents.providers.http_adapters.urlopen", side_effect=fake_urlopen):
            openhands._request_json(
                "POST", "https://app.all-hands.dev/api/v1/app-conversations",
                _config(), {"initial_message": {"content": []}},
            )
        self.assertEqual(sent["request"].get_method(), "POST")
        self.assertEqual(
            json.loads(sent["request"].data),
            {"initial_message": {"content": []}},
        )

    def test_a_bare_array_response_is_accepted(self):
        with patch(
            "openfooty_agents.providers.http_adapters.urlopen",
            return_value=_FakeResponse([{"app_conversation_id": "conv-1"}]),
        ):
            result = openhands._request_json(
                "GET", "https://app.all-hands.dev/api/v1/app-conversations/start-tasks",
                _config(),
            )
        self.assertEqual(result, [{"app_conversation_id": "conv-1"}])

    def test_quota_failure_keeps_the_classification_and_hides_the_body(self):
        error = HTTPError(
            "https://app.all-hands.dev/api/v1/app-conversations", 429, "limited", {},
            io.BytesIO(b'{"error":"daily quota exhausted for not-a-real-credential"}'),
        )
        with patch("openfooty_agents.providers.http_adapters.urlopen", side_effect=error):
            with self.assertRaises(ProviderError) as caught:
                openhands._request_json(
                    "GET", "https://app.all-hands.dev/api/v1/app-conversations", _config(),
                )
        self.assertEqual(caught.exception.provider, "openhands")
        self.assertEqual(caught.exception.kind, FailureKind.QUOTA_EXHAUSTED)
        self.assertNotIn("not-a-real-credential", str(caught.exception))


class TaskTests(unittest.TestCase):
    def test_start_task_sends_one_bounded_prompt_and_the_selection(self):
        transport = _Transport({"app_conversation_id": "conv-1", "execution_status": "running"})
        with patch.object(openhands, "_request_json", transport):
            start_task(
                "Investigate the failing test.",
                repository="OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox",
                branch="main",
                config=_config(),
            )
        self.assertEqual(len(transport.calls), 1)
        call = transport.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertTrue(call["url"].endswith("/api/v1/app-conversations"))
        self.assertEqual(
            call["payload"],
            {
                "initial_message": {
                    "content": [{"type": "text", "text": "Investigate the failing test."}],
                },
                "selected_repository": "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox",
                "selected_branch": "main",
            },
        )

    def test_empty_and_oversized_prompts_are_refused_before_any_call(self):
        transport = _Transport()
        with patch.object(openhands, "_request_json", transport):
            with self.assertRaises(ProviderError) as caught:
                start_task("   ", config=_config())
            self.assertEqual(caught.exception.kind, FailureKind.INVALID_OUTPUT)
            with self.assertRaises(ValueError):
                start_task("x" * (openhands._MAX_PROMPT_CHARS + 1), config=_config())
        self.assertEqual(transport.calls, [])

    def test_start_task_id_is_not_mistaken_for_a_conversation_id(self):
        # The start-task lookup answers with a bare array, not an items envelope.
        transport = _Transport([{"id": "start-1", "app_conversation_id": "conv-9"}])
        with patch.object(openhands, "_request_json", transport):
            conversation_id = wait_for_start_task(
                {"id": "start-1", "app_conversation_id": None}, config=_config(),
            )
        self.assertEqual(conversation_id, "conv-9")
        self.assertEqual(transport.calls[0]["method"], "GET")
        self.assertIn("/api/v1/app-conversations/start-tasks?ids=start-1", transport.calls[0]["url"])

    def test_a_synchronous_start_returns_its_own_id(self):
        transport = _Transport()
        with patch.object(openhands, "_request_json", transport):
            conversation_id = wait_for_start_task(
                {"id": "conv-1", "execution_status": "running"}, config=_config(),
            )
        self.assertEqual(conversation_id, "conv-1")
        self.assertEqual(transport.calls, [])

    def test_conversation_is_polled_until_it_settles(self):
        transport = _Transport(
            {"items": [{"execution_status": "running"}]},
            {"items": [{"execution_status": "running"}]},
            {"items": [{"execution_status": "finished", "conversation_ui_url": "https://ui/1"}]},
        )
        with patch.object(openhands, "_request_json", transport):
            record = wait_for_conversation("conv-1", config=_config(), sleep=lambda _: None)
        self.assertEqual(record["execution_status"], "finished")
        self.assertEqual(len(transport.calls), 3)
        for call in transport.calls:
            self.assertIn("/api/v1/app-conversations?ids=conv-1", call["url"])

    def test_an_unsettled_conversation_defers_instead_of_blocking(self):
        transport = _Transport(*[{"items": [{"execution_status": "running"}]}] * 3)
        with patch.object(openhands, "_request_json", transport):
            with self.assertRaises(ProviderError) as caught:
                wait_for_conversation("conv-1", config=_config(max_polls=3), sleep=lambda _: None)
        self.assertEqual(caught.exception.kind, FailureKind.TRANSIENT)
        self.assertEqual(len(transport.calls), 3)

    def test_the_newest_assistant_message_is_the_reply(self):
        # The endpoint is asked for newest first, so the first assistant
        # message in the page is the reply.
        transport = _Transport({"items": [
            {"kind": "ActionEvent", "source": "agent", "tool_name": "terminal"},
            {"kind": "MessageEvent", "source": "user", "message": {"content": "newer user turn"}},
            {"kind": "MessageEvent", "source": "agent", "llm_message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "final "}, {"type": "text", "text": "answer"}],
            }},
            {"kind": "MessageEvent", "source": "agent", "llm_message": {"content": "older"}},
        ]})
        with patch.object(openhands, "_request_json", transport):
            text = last_assistant_text("conv-1", config=_config())
        self.assertEqual(text, "final answer")
        self.assertIn(
            "/api/v1/conversation/conv-1/events/search?limit=100&sort_order=TIMESTAMP_DESC",
            transport.calls[0]["url"],
        )

    def test_a_plain_message_envelope_is_still_accepted(self):
        transport = _Transport({"items": [{
            "kind": "MessageEvent", "source": "assistant",
            "message": {"content": [{"type": "text", "text": "compatible"}]},
        }]})
        with patch.object(openhands, "_request_json", transport):
            self.assertEqual(last_assistant_text("conv-1", config=_config()), "compatible")

    def test_a_reply_that_is_still_syncing_is_read_on_a_bounded_retry(self):
        transport = _Transport(
            {"items": []},
            {"items": [{"kind": "MessageEvent", "source": "agent",
                       "llm_message": {"content": "ready"}}]},
        )
        with patch.object(openhands, "_request_json", transport):
            text = wait_for_reply("conv-1", config=_config(), sleep=lambda _: None)
        self.assertEqual(text, "ready")
        self.assertEqual(len(transport.calls), 2)

    def test_a_lookup_id_is_percent_encoded_in_the_query(self):
        # The shared endpoint builder encodes query values, so an id with a
        # reserved character cannot break the request.
        transport = _Transport({"items": [{"app_conversation_id": "conv-1"}]})
        with patch.object(openhands, "_request_json", transport):
            resolved = wait_for_start_task(
                {"id": "start&task=1"}, config=_config(), sleep=lambda _: None,
            )
        self.assertEqual(resolved, "conv-1")
        self.assertIn("ids=start%26task%3D1", transport.calls[0]["url"])

    def test_another_conversations_record_is_not_accepted(self):
        transport = _Transport({"items": [
            {"id": "conv-other", "execution_status": "finished"},
        ]})
        with patch.object(openhands, "_request_json", transport):
            with self.assertRaises(ProviderError) as caught:
                wait_for_conversation("conv-1", config=_config(), sleep=lambda _: None)
        self.assertEqual(caught.exception.kind, FailureKind.INVALID_OUTPUT)

    def test_a_non_mapping_record_is_skipped_instead_of_crashing(self):
        transport = _Transport(
            {"app_conversation_id": "conv-1"},
            {"items": ["not-a-record"]},
            {"items": [{"execution_status": "finished"}]},
        )
        with patch.object(openhands, "_request_json", transport):
            record = wait_for_conversation("conv-1", config=_config(), sleep=lambda _: None)
        self.assertEqual(record["execution_status"], "finished")

    def test_a_missing_conversation_is_a_permanent_read_failure(self):
        # The shared request helper classifies every HTTP status, so a GET for a
        # conversation that does not exist fails as configuration instead of
        # being retried as a sync delay.
        error = HTTPError(
            "https://app.example/api/v1/app-conversations?ids=conv-1",
            404, "Not Found", {},
            io.BytesIO(b'{"detail": "conversation not found"}'),
        )
        with patch("openfooty_agents.providers.http_adapters.urlopen", side_effect=error):
            with self.assertRaises(ProviderError) as caught:
                wait_for_conversation("conv-1", config=_config(), sleep=lambda _: None)
        self.assertEqual(caught.exception.kind, FailureKind.CONFIGURATION)

    def test_a_page_without_a_reply_is_retried_then_malformed(self):
        # The sandbox publishes the prompt and the conversation state before the
        # reply, so a page without an agent message is retried and only reported
        # as malformed once the bounded wait is spent.
        page = {"items": [
            {"kind": "MessageEvent", "source": "user", "message": {"content": "only a prompt"}},
        ]}
        transport = _Transport(*[page] * _config().reply_polls)
        with patch.object(openhands, "_request_json", transport):
            with self.assertRaises(ProviderError) as caught:
                wait_for_reply("conv-1", config=_config(), sleep=lambda _: None)
        self.assertEqual(caught.exception.kind, FailureKind.INVALID_OUTPUT)
        self.assertEqual(len(transport.calls), _config().reply_polls)

    def test_an_empty_event_page_is_transient(self):
        transport = _Transport({"items": []})
        with patch.object(openhands, "_request_json", transport):
            with self.assertRaises(ProviderError) as caught:
                last_assistant_text("conv-1", config=_config())
        self.assertEqual(caught.exception.kind, FailureKind.TRANSIENT)

    def test_a_page_of_non_events_is_malformed_rather_than_empty(self):
        # The page answered with entries, so nothing is still syncing; an entry
        # that is not an event is a defect a retry would only hide.
        transport = _Transport({"items": ["not an event", 7]})
        with patch.object(openhands, "_request_json", transport):
            with self.assertRaises(ProviderError) as caught:
                wait_for_reply("conv-1", config=_config(), sleep=lambda _: None)
        self.assertEqual(caught.exception.kind, FailureKind.INVALID_OUTPUT)
        self.assertEqual(len(transport.calls), 1)

    def test_a_conversation_without_an_agent_message_is_still_syncing(self):
        transport = _Transport({"items": [
            {"kind": "MessageEvent", "source": "user", "message": {"content": "only a prompt"}},
        ]})
        with patch.object(openhands, "_request_json", transport):
            with self.assertRaises(ProviderError) as caught:
                last_assistant_text("conv-1", config=_config())
        self.assertEqual(caught.exception.kind, FailureKind.TRANSIENT)

    def test_run_task_reports_the_conversation_and_never_the_key(self):
        transport = _Transport(
            {"app_conversation_id": "conv-1"},
            {"items": [{"execution_status": "finished", "conversation_ui_url": "https://ui/1"}]},
            {"items": [{
                "kind": "MessageEvent", "source": "agent",
                "llm_message": {"role": "assistant", "content": [{"type": "text", "text": "ready"}]},
            }]},
        )
        with patch.object(openhands, "_request_json", transport):
            task = run_task("Reply ready", config=_config(), sleep=lambda _: None)
        self.assertEqual(task.text, "ready")
        self.assertEqual(task.conversation_id, "conv-1")
        self.assertEqual(task.execution_status, "finished")
        self.assertEqual(task.conversation_ui_url, "https://ui/1")
        self.assertNotIn("not-a-real-credential", repr(task))

    def test_an_errored_conversation_is_a_retryable_execution_failure(self):
        transport = _Transport(
            {"app_conversation_id": "conv-1"},
            {"items": [{"execution_status": "error"}]},
        )
        with patch.object(openhands, "_request_json", transport):
            with self.assertRaises(ProviderError) as caught:
                run_task("Reply ready", config=_config(), sleep=lambda _: None)
        self.assertEqual(caught.exception.kind, FailureKind.TRANSIENT)

    def test_a_stopped_conversation_can_never_answer(self):
        transport = _Transport(
            {"app_conversation_id": "conv-1"},
            {"items": [{"execution_status": "stopped"}]},
        )
        with patch.object(openhands, "_request_json", transport):
            with self.assertRaises(ProviderError) as caught:
                run_task("Reply ready", config=_config(), sleep=lambda _: None)
        self.assertEqual(caught.exception.kind, FailureKind.INVALID_OUTPUT)

    def test_probe_reports_a_digest_instead_of_the_reply(self):
        transport = _Transport(
            {"app_conversation_id": "conv-1"},
            {"items": [{"execution_status": "finished"}]},
            {"items": [{
                "kind": "MessageEvent", "source": "agent",
                "llm_message": {"role": "assistant", "content": "sensitive reply"},
            }]},
        )
        with patch.dict("os.environ", ATTESTED, clear=True), patch.object(
            openhands, "_request_json", transport,
        ), patch.object(openhands.time, "sleep", lambda _: None):
            report = probe("Reply ready")
        self.assertEqual(report["conversation_id"], "conv-1")
        self.assertEqual(report["reply_chars"], len("sensitive reply"))
        self.assertEqual(
            report["reply_sha256"],
            hashlib.sha256(b"sensitive reply").hexdigest(),
        )
        self.assertNotIn("sensitive reply", json.dumps(report))
        self.assertNotIn("not-a-real-credential", json.dumps(report))


if __name__ == "__main__":
    unittest.main()
