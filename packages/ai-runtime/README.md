# AI runtime sidecar

One attempt, one model, one answer. The sidecar is the only place that calls the
Vercel AI SDK; everything that decides *whether* to call it — routing, quota,
cooldown, fallback order, cost confirmation — stays in Python, where the ledger is
written.

## Why a sidecar and not a rewrite

The Python control plane already holds the audited policy, the cooldown store, the
provider quota ledger and the exact-head review evidence. Moving those to Node
would be a rewrite with a new class of bug and no gain. The sidecar takes the one
piece that benefits from the SDK: a typed, schema-aware model call.

## Contract

`POST /v1/generate`, bearer token required, JSON in, JSON out. The token is
`AI_RUNTIME_TOKEN` (16 characters minimum) and is compared in full, so a wrong
token is refused before any provider is contacted.

```json
{
  "provider": "workers-ai | gemini | nvidia | ai-gateway | openai-compatible",
  "model": "gemini-3.5-flash-lite",
  "prompt": "…",
  "system": "optional",
  "mode": "text | object",
  "schema": {"type": "object", "…": "required in object mode"},
  "max_output_tokens": 512
}
```

Success is `200` with `{"ok": true, "text" | "value", "usage", "provider", "model"}`.
A provider fault is `200` with `{"ok": false, "kind": …, "detail": …}` so the caller
routes on `kind` exactly as it routes any other lane failure. `kind` is the same
vocabulary as `FailureKind` in `openfooty_agents/providers/routing.py`; a test
reads that file and fails if the two lists drift.

Transport answers are `400` (bad request, or model outside the allowlist), `401`
(bad token), `403` (`AI_SDK_ZERO_COST_CONFIRMED` not true), `404`, `405`.

## Variables

Two groups of variables meet in this process, and they answer different questions.
The `AI_SDK_*` names belong to the sidecar itself (its own gate and its own
allowlist). The `AI_GATEWAY_*`, `GEMINI_*`, `NVIDIA_*` and `CLOUDFLARE_*` names
belong to the providers it calls. The sidecar does not read the Python provider
configuration: it receives a provider id and a model in each request and reads the
credential for that provider from its own environment.

| Variable | Read by | Meaning |
| --- | --- | --- |
| `AI_SDK_ZERO_COST_CONFIRMED` | sidecar | `true` or every request is refused with `403` |
| `AI_SDK_ALLOWED_MODELS` | sidecar | comma-separated `provider:model` pairs; anything else is `400` |
| `AI_RUNTIME_TOKEN` | sidecar, Python client | bearer token, at least 16 characters, loopback only |
| `AI_RUNTIME_PORT` | sidecar | port to listen on, default 8791 |
| `AI_GATEWAY_BASE_URL` | `ai-gateway` provider | the owner's OpenAI-compatible gateway |
| `AI_GATEWAY_API_KEY` | `ai-gateway` provider | optional; with no key no Authorization header is sent |
| `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN` | `workers-ai` provider | account-scoped Workers AI URL |
| `GEMINI_API_KEY` | `gemini` provider | Gemini's OpenAI-compatible surface |
| `NVIDIA_API_KEY`, `NVIDIA_BASE_URL` | `nvidia` provider | NIM; the base URL may be repinned |
| `AI_SDK_BASE_URL`, `AI_SDK_API_KEY` | `openai-compatible` provider | any other OpenAI-compatible endpoint |

So a request for `{"provider": "ai-gateway", "model": "openai/gpt-oss-120b"}`
needs `AI_GATEWAY_BASE_URL`, and `AI_SDK_ALLOWED_MODELS` must contain
`ai-gateway:openai/gpt-oss-120b`. A model reaches a provider only when both the
allowlist and that provider's own configuration agree, and the sidecar refuses
anything else with a fixed reason rather than guessing.

The `openai-compatible` provider keeps the `AI_SDK_*` names on purpose: its job is
to reach an endpoint that is not one of the four above, and the Python provider
entry that used to hold those names is now `ai_gateway`.

## Cost and credential rules

- `AI_SDK_ZERO_COST_CONFIRMED=true` is required. Without it every attempt is
  refused; the sidecar cannot spend by accident.
- Provider credentials are read from the sidecar's own environment and never from
  a request body, which keeps request logs safe to keep.
- The server binds `127.0.0.1` only. The Python client refuses a non-loopback
  `base_url` unless `allow_remote` is passed deliberately.

## Running it

```bash
npm install ai@7.1.20 @ai-sdk/openai-compatible@3.0.112   # once, in this directory
AI_RUNTIME_TOKEN=… AI_SDK_ZERO_COST_CONFIRMED=true \
AI_SDK_ALLOWED_MODELS="gemini:gemini-3.5-flash-lite" \
GEMINI_API_KEY=… node src/server.mjs
```

From Python:

```python
from openfooty_agents.providers.ai_runtime import AiRuntimeClient

client = AiRuntimeClient("http://127.0.0.1:8791", token)
reply = client.generate(provider="gemini", model="gemini-3.5-flash-lite", prompt="…")
```

## Tests

`node --test test/` needs no dependencies: the contract, transport and guard tests
run against a real HTTP server on an ephemeral port. The assertions that exercise
the AI SDK itself use `MockLanguageModelV3` from `ai/test` and skip themselves when
`ai` is not installed, which is why CI needs no `npm install` and stays offline.

Verified locally with `ai@7.1.20` and `@ai-sdk/openai-compatible@3.0.112`:
`generateText`, `generateObject` and `jsonSchema` are exercised through the SDK, and
the whole path was run end to end (Python client → sidecar → SDK → an
OpenAI-compatible endpoint on loopback) for both text and object modes.
