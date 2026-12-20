# OpenHands agent runtime

**Status:** candidate. `openhands` is registered in the provider manifest, the
readiness preflight and the roster's provider list, and it is disabled
(`"enabled": false`) until the owner attests the account allowance and runs the
bounded smoke probe. It is not wired into autonomous dispatch, and it is absent
from `role_routing`, so no seat can select it.

## Why it is a runtime and not a provider lane

Every other entry in `providers/` answers one chat completion. OpenHands answers
a task: the conversation runs its own tools inside its own sandbox, so the reply
is a claim about work that happened somewhere else, not a model completion.
That difference drives three rules:

- the adapter starts exactly one conversation per task, polls a bounded number
  of times, and returns the last assistant message as an **untrusted proposal**;
- the existing patch schema, path allowlist, base-SHA check, tree attestation
  and trusted test executor still decide whether anything is applied — the
  runtime cannot publish a pull request, approve a review, merge, or write the
  ledger, and the adapter makes no call that would;
- it is never a reviewer or auditor lane. `role_routing.providers_for_role`
  never returns `openhands`, so an independent review cannot be produced by the
  runtime that wrote the change.

## API calls the adapter makes

All calls use `Authorization: Bearer <OPENHANDS_API_KEY>` against the pinned
base URL `https://app.all-hands.dev`.

| Call | Purpose |
| --- | --- |
| `POST /api/v1/app-conversations` | start one conversation with the bounded task prompt |
| `GET /api/v1/app-conversations/start-tasks?ids=<start_task_id>` | resolve `app_conversation_id` when the start is asynchronous; answers with a bare array |
| `GET /api/v1/app-conversations?ids=<app_conversation_id>` | read `execution_status` until it settles |
| `GET /api/v1/conversation/<app_conversation_id>/events/search?limit=100&sort_order=TIMESTAMP_DESC` | read the newest agent `MessageEvent` |

The event endpoint returns oldest first by default, so a long run hides its
reply behind the first hundred events; the adapter asks for the newest page
explicitly. The reply arrives as a `MessageEvent` whose source is `agent` (a
compatible deployment may label it `assistant`, which is accepted too), and the
user's own turn is source `user`.

The run status also settles before the sandbox's events reach the app server: a
finished conversation can answer with an empty event page for a few seconds. The
adapter therefore reads the reply on a short bounded retry: `config.reply_polls`
reads (24 by default) at the poll interval, after which the run is reported as
having no usable output. Only an empty page is retried; a page that already holds
events but no agent text is malformed and fails immediately, so a defect is never
disguised as a sync delay.

A start-task record carries its own `id` and a null `app_conversation_id`; a
conversation record carries an execution or sandbox status. The adapter keeps
the two apart, because passing a start-task id to a conversation endpoint is a
404 on every later call. A settled record whose `id` names another conversation
is rejected instead of being accepted as this task's run.

The start payload carries the optional `selected_repository` and
`selected_branch` selectors from the app-conversation schema. A deployment that
ignores them still receives the bounded prompt, and the adapter never treats the
selection as a sandbox guarantee.

`execution_status` is polled until it reads `finished`, `error` or `stopped`.
`error` is a retryable execution failure, `stopped` was abandoned and can never
answer, and a conversation still running after `max_polls` raises a transient
failure so the caller can decide to poll again on a later cycle rather than
blocking the run.

The reads reuse the shared request helper, so every HTTP status is classified
once for the whole provider layer: a missing conversation (`404`) is a
configuration failure rather than a transient sync delay, and only transport
errors and the documented transient codes are retried.

## Configuration

| Name | Kind | Meaning |
| --- | --- | --- |
| `OPENHANDS_API_KEY` | secret | Bearer key for the OpenHands app server |
| `OPENHANDS_ZERO_COST_CONFIRMED` | secret/variable | must be `true` before any call; the owner attests the account allowance |
| `OPENHANDS_BASE_URL` | variable | optional self-hosted app server; a non-default value also needs `OPENHANDS_SELF_HOSTED_CONFIRMED=true` and an `https://` URL |
| `OPENHANDS_SELF_HOSTED_CONFIRMED` | secret/variable | must be `true` before a non-default base URL is accepted |

Missing key or attestation raises a configuration failure, so an unconfigured
repository reports `openhands` as not ready in
`python -m openfooty_agents.providers.readiness` instead of calling out. No value
is ever logged, and no credential belongs in this repository.

## Bounded smoke probe

```bash
OPENHANDS_API_KEY=... OPENHANDS_ZERO_COST_CONFIRMED=true \
  python -m openfooty_agents.providers.openhands \
  --prompt "Reply with the single word: ready" \
  --repository OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox
```

The probe prints the conversation id, the UI URL, the execution status, and the
reply length and SHA-256 — never the reply text and never the key. The
`openhands-agent-smoke` workflow runs the same probe on manual dispatch.

A successful probe proves the credential and the request shape. It does not
qualify the runtime for unattended dispatch: that needs the comparison against
the existing executor described in
[OpenCode disposable worker](OPENCODE_WORKER_DESIGN.md), run on the same bounded
tasks, with the existing gates unchanged.
