"""OpenHands Cloud agent-runtime adapter.

OpenHands is an agent runtime, not a chat-completions model: one task is one
conversation that runs its own tools inside a sandbox. This adapter starts
exactly one conversation, waits for it to settle, and returns the last assistant
message as an untrusted proposal. It never approves, merges, publishes, or
writes ledger state, and it is deliberately absent from the reviewer lanes so an
independent review is never produced by the runtime that wrote the change.

The API key and the owner attestation are read from the environment and never
logged. See ``docs/OPENHANDS_AGENT.md`` for the boundary and the smoke probe.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
import sys
import time
from typing import Callable, Mapping
from urllib.parse import quote, urlencode

from openfooty_agents.providers.http_adapters import ProviderError, _post
from openfooty_agents.providers.routing import FailureKind

PROVIDER = "openhands"
API_KEY_ENV = "OPENHANDS_API_KEY"
ZERO_COST_CONFIRMATION_ENV = "OPENHANDS_ZERO_COST_CONFIRMED"
SELF_HOSTED_CONFIRMATION_ENV = "OPENHANDS_SELF_HOSTED_CONFIRMED"
BASE_URL_ENV = "OPENHANDS_BASE_URL"
DEFAULT_BASE_URL = "https://app.all-hands.dev"

TERMINAL_EXECUTION_STATUSES = frozenset({"finished", "error", "stopped"})
_FAILED_EXECUTION_STATUSES = frozenset({"error", "stopped"})
_EVENT_PAGE_LIMIT = 100
_MAX_PROMPT_CHARS = 60000
# Real conversations emit the agent's reply with source "agent"; "assistant" is
# accepted too so a compatible deployment is not rejected on the label alone.
_AGENT_MESSAGE_SOURCES = frozenset({"agent", "assistant"})


@dataclass(frozen=True)
class OpenHandsConfig:
    api_key: str
    base_url: str = DEFAULT_BASE_URL
    timeout_seconds: int = 60
    poll_interval_seconds: float = 5.0
    max_polls: int = 60
    # The app server exposes sandbox events later than the run status, so the
    # reply is read on its own bounded retry window.
    reply_polls: int = 24


@dataclass(frozen=True)
class OpenHandsTask:
    """Result of one bounded OpenHands conversation."""

    text: str
    conversation_id: str
    execution_status: str
    conversation_ui_url: str | None = None


def _pinned_base_url(values: Mapping[str, str]) -> str:
    requested = values.get(BASE_URL_ENV, "").strip().rstrip("/")
    if not requested or requested == DEFAULT_BASE_URL:
        return DEFAULT_BASE_URL
    # A different host is a self-hosted deployment. It is only reachable after
    # the owner says so, and only over TLS, so a free-tier key cannot be pointed
    # at an unverified endpoint by an environment override alone.
    if values.get(SELF_HOSTED_CONFIRMATION_ENV, "").strip().lower() != "true":
        raise ProviderError(PROVIDER, FailureKind.CONFIGURATION)
    if not requested.startswith("https://"):
        raise ProviderError(PROVIDER, FailureKind.CONFIGURATION)
    return requested


def load_config(environ: Mapping[str, str] | None = None) -> OpenHandsConfig:
    """Return the OpenHands runtime configuration, or fail closed."""
    values = os.environ if environ is None else environ
    api_key = values.get(API_KEY_ENV, "").strip()
    # Credentials alone never authorize a call. The owner must confirm that this
    # account cannot incur spend this repository has not approved.
    if not api_key:
        raise ProviderError(PROVIDER, FailureKind.CONFIGURATION)
    if values.get(ZERO_COST_CONFIRMATION_ENV, "").strip().lower() != "true":
        raise ProviderError(PROVIDER, FailureKind.CONFIGURATION)
    return OpenHandsConfig(api_key=api_key, base_url=_pinned_base_url(values))


def _endpoint(config: OpenHandsConfig, path: str, params: Mapping[str, str] | None = None) -> str:
    url = config.base_url.rstrip("/") + path
    if params:
        url += "?" + urlencode(params)
    return url


def _request_json(
    method: str,
    url: str,
    config: OpenHandsConfig,
    payload: dict | None = None,
) -> dict | list:
    headers = {"Authorization": f"Bearer {config.api_key}"}
    try:
        result = _post(
            url, payload, headers, config.timeout_seconds,
            method=method, allow_list=True,
        )
    except ProviderError as exc:
        if exc.provider != "provider":
            raise
        raise ProviderError(
            PROVIDER, exc.kind, exc.status_code,
            retry_after_seconds=exc.retry_after_seconds,
            daily_quota_exhausted=exc.daily_quota_exhausted,
        ) from None
    return result


def _items(record) -> list:
    """Return the event or record list from either envelope shape.

    The app server wraps most collections in ``{"items": [...]}``, but the
    start-task lookup answers with a bare array.
    """
    if isinstance(record, list):
        return record
    items = record.get("items") if isinstance(record, dict) else None
    return items if isinstance(items, list) else []


def _first_item(record) -> dict:
    for item in _items(record):
        if isinstance(item, dict):
            return item
    return {}


def _conversation_id(record: Mapping) -> str | None:
    """Return the conversation id, or None while the record is still a start task.

    A start task carries its own ``id`` and a null ``app_conversation_id``; a
    conversation record carries an execution or sandbox status. Returning the
    start-task id as a conversation id would 404 on every later call.
    """
    value = record.get("app_conversation_id")
    if isinstance(value, str) and value.strip():
        return value.strip()
    if "execution_status" not in record and "sandbox_status" not in record:
        return None
    value = record.get("id")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _content_text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "".join(
            part["text"] for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ).strip()
    if isinstance(content, dict) and isinstance(content.get("text"), str):
        return content["text"].strip()
    return ""


def _message_text(event: Mapping) -> str:
    """Return the text of a message event.

    The app server nests the message under ``llm_message``; ``message`` and a
    top-level ``content`` are accepted as the compatible shapes.
    """
    for key in ("llm_message", "message"):
        message = event.get(key)
        if isinstance(message, dict):
            text = _content_text(message.get("content"))
            if text:
                return text
    return _content_text(event.get("content"))


def start_task(
    prompt: str,
    *,
    repository: str | None = None,
    branch: str | None = None,
    config: OpenHandsConfig | None = None,
) -> dict:
    """Create one conversation for one bounded task."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ProviderError(PROVIDER, FailureKind.INVALID_OUTPUT)
    if len(prompt) > _MAX_PROMPT_CHARS:
        raise ValueError(f"prompt exceeds {_MAX_PROMPT_CHARS} characters")
    selected = config or load_config()
    payload: dict = {"initial_message": {"content": [{"type": "text", "text": prompt}]}}
    if isinstance(repository, str) and repository.strip():
        payload["selected_repository"] = repository.strip()
    if isinstance(branch, str) and branch.strip():
        payload["selected_branch"] = branch.strip()
    return _request_json(
        "POST", _endpoint(selected, "/api/v1/app-conversations"), selected, payload,
    )


def wait_for_start_task(
    start: dict,
    *,
    config: OpenHandsConfig,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Resolve the ``app_conversation_id`` from a possibly asynchronous start."""
    conversation_id = _conversation_id(start)
    if conversation_id is not None:
        return conversation_id
    start_task_id = start.get("id")
    if not isinstance(start_task_id, str) or not start_task_id.strip():
        raise ProviderError(PROVIDER, FailureKind.INVALID_OUTPUT)
    for poll in range(config.max_polls):
        if poll:
            sleep(config.poll_interval_seconds)
        record = _request_json(
            "GET",
            _endpoint(config, "/api/v1/app-conversations/start-tasks", {"ids": start_task_id.strip()}),
            config,
        )
        conversation_id = _conversation_id(_first_item(record))
        if conversation_id is not None:
            return conversation_id
    raise ProviderError(PROVIDER, FailureKind.TRANSIENT)


def wait_for_conversation(
    conversation_id: str,
    *,
    config: OpenHandsConfig,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Poll one conversation until it settles, then return its record."""
    record: dict = {}
    for poll in range(config.max_polls):
        if poll:
            sleep(config.poll_interval_seconds)
        record = _request_json(
            "GET",
            _endpoint(config, "/api/v1/app-conversations", {"ids": conversation_id}),
            config,
        )
        item = _first_item(record)
        status = str(item.get("execution_status") or "").strip().lower()
        if status in TERMINAL_EXECUTION_STATUSES:
            # A filtered read can return another conversation; settling on it
            # would hand this task someone else's reply.
            returned = {
                str(item.get(key) or "").strip()
                for key in ("id", "app_conversation_id")
            } - {""}
            if returned and conversation_id not in returned:
                raise ProviderError(PROVIDER, FailureKind.INVALID_OUTPUT)
            return item
    # A conversation still running is a deferred task, not a failure to retry
    # inline: the caller decides whether to poll again on a later cycle.
    raise ProviderError(PROVIDER, FailureKind.TRANSIENT)


def last_assistant_text(conversation_id: str, *, config: OpenHandsConfig) -> str:
    """Return the newest assistant message in the conversation.

    The event endpoint returns oldest first by default, which on a long run
    hides the reply behind the first hundred events, so the newest page is
    requested explicitly and the first assistant message in it wins.
    """
    record = _request_json(
        "GET",
        _endpoint(
            config,
            f"/api/v1/conversation/{quote(conversation_id, safe='')}/events/search",
            {"limit": str(_EVENT_PAGE_LIMIT), "sort_order": "TIMESTAMP_DESC"},
        ),
        config,
    )
    items = _items(record)
    events = [event for event in items if isinstance(event, dict)]
    for event in events:
        if event.get("kind") != "MessageEvent":
            continue
        if str(event.get("source") or "").strip().lower() not in _AGENT_MESSAGE_SOURCES:
            continue
        text = _message_text(event)
        if text:
            return text
    if len(events) != len(items):
        # A page whose entries are not events is malformed, so retrying it
        # would only hide the defect.
        raise ProviderError(PROVIDER, FailureKind.INVALID_OUTPUT)
    # A well-formed page without an agent message is still syncing: the sandbox
    # publishes the conversation state and the prompt before the reply.
    raise ProviderError(PROVIDER, FailureKind.TRANSIENT)


def wait_for_reply(
    conversation_id: str,
    *,
    config: OpenHandsConfig,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Read the reply once the sandbox has published it.

    A finished run publishes its state and the prompt before the agent message,
    so a well-formed page without a reply is retried a bounded number of times
    before it is reported as malformed. A malformed page, and any other
    failure, is raised on the first read.
    """
    for poll in range(config.reply_polls):
        if poll:
            sleep(config.poll_interval_seconds)
        try:
            return last_assistant_text(conversation_id, config=config)
        except ProviderError as exc:
            # A well-formed page without a reply is still syncing; a malformed
            # page is a defect and was raised as INVALID_OUTPUT already.
            if exc.kind is FailureKind.TRANSIENT:
                continue
            raise
    raise ProviderError(PROVIDER, FailureKind.INVALID_OUTPUT)


def run_task(
    prompt: str,
    *,
    repository: str | None = None,
    branch: str | None = None,
    config: OpenHandsConfig | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> OpenHandsTask:
    """Run one bounded task and return its untrusted final message."""
    selected = config or load_config()
    start = start_task(prompt, repository=repository, branch=branch, config=selected)
    conversation_id = wait_for_start_task(start, config=selected, sleep=sleep)
    record = wait_for_conversation(conversation_id, config=selected, sleep=sleep)
    status = str(record.get("execution_status") or "").strip().lower()
    if status in _FAILED_EXECUTION_STATUSES:
        # The conversation ended without a reply. A sandbox error is an
        # execution failure a later cycle may retry; a stopped run was
        # abandoned and can never answer.
        raise ProviderError(
            PROVIDER,
            FailureKind.TRANSIENT if status == "error" else FailureKind.INVALID_OUTPUT,
        )
    ui_url = record.get("conversation_ui_url")
    return OpenHandsTask(
        text=wait_for_reply(conversation_id, config=selected, sleep=sleep),
        conversation_id=conversation_id,
        execution_status=status,
        conversation_ui_url=ui_url if isinstance(ui_url, str) and ui_url.strip() else None,
    )


def probe(prompt: str, *, repository: str | None = None, branch: str | None = None) -> dict:
    """Run one bounded probe and report metadata only, never the reply text."""
    config = load_config()
    task = run_task(prompt, repository=repository, branch=branch, config=config)
    return {
        "provider": PROVIDER,
        "conversation_id": task.conversation_id,
        "conversation_ui_url": task.conversation_ui_url,
        "execution_status": task.execution_status,
        "reply_chars": len(task.text),
        "reply_sha256": hashlib.sha256(task.text.encode("utf-8")).hexdigest(),
        "credentials_printed": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one bounded OpenHands task")
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--repository", default=None)
    parser.add_argument("--branch", default=None)
    args = parser.parse_args(argv)
    try:
        report = probe(args.prompt, repository=args.repository, branch=args.branch)
    except ProviderError as exc:
        print(json.dumps({"provider": PROVIDER, "error_kind": exc.kind.value}), file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
