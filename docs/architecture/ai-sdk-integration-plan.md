# Vercel AI SDK integration plan

**Status:** Phase 3 design. Nothing installed; no dependency or workflow changed.
**Basis:** [current-state-audit.md](current-state-audit.md), [target-architecture.md](target-architecture.md).
**Sources checked on 2026-12-26** (official docs and the npm registry, not memory):

| Fact | Value | Source |
| --- | --- | --- |
| `ai` latest | `7.1.20` | `npm view ai version` |
| Node requirement | `"node": ">=22"`; Node 18/20 unsupported | https://ai-sdk.dev/docs/migration-guides/migration-guide-7-0 |
| Node guidance | "prefer **Node.js 24 (LTS)** or **Node.js 26**" (22 reached end-of-maintenance 2026-04-30) | same page, §Minimum Node.js Version |
| `@ai-sdk/google` | `4.0.149` | `npm view @ai-sdk/google version` |
| `@ai-sdk/openai-compatible` | `3.0.112` | `npm view @ai-sdk/openai-compatible version` |
| `@openrouter/ai-sdk-provider` | `3.1.0` | `npm view @openrouter/ai-sdk-provider version` |
| `zod` | `4.6.7` | `npm view zod version` |
| Structured output API | `generateText` + `output: Output.object({ schema })` | https://ai-sdk.dev/docs/ai-sdk-core/generating-structured-data |
| Agent API | `ToolLoopAgent` | https://ai-sdk.dev/docs/agents/building-agents |
| Telemetry | `@ai-sdk/otel` + `registerTelemetry(new OpenTelemetry())`, opt-out `telemetry: { isEnabled: false }` | https://ai-sdk.dev/docs/ai-sdk-core/telemetry |
| Usage | `result.usage` aggregates all steps; `result.totalUsage` deprecated; `result.finalStep` for the last step | https://ai-sdk.dev/docs/ai-sdk-core/generating-text |
| Renames in v7 | `system`→`instructions`, `onFinish`→`onEnd`, `fullStream`→`stream`, `stepCountIs`→`isStepCount` | https://ai-sdk.dev/docs/migration-guides/migration-guide-7-0 |

Two facts from the repository audit constrain the plan more than the SDK documentation does:

1. The runtime is **Python**, and the CI already has Node 22 for `clock/` tests — so a Node sidecar is possible today with no new infrastructure.
2. The repository already has a provider literally named `ai_sdk` in `config/provider_manifest.json`, which is **not** the AI SDK: it is a keyless OpenAI-compatible gateway (`openfooty_agents/providers/http_adapters.py`). Keeping that name while adding the SDK would guarantee confusion. **Resolved in the sidecar change:** the provider id is now `ai_gateway`, its variables are `AI_GATEWAY_*`, and the `AI_SDK_*` namespace belongs to `packages/ai-runtime` alone. The old variable names are not aliased; the owner renames four repository variables, as recorded in `migration-checklist.md` (0.2).

---

## 1. What AI SDK is responsible for here

Per Part 4.1, the SDK standardises model interaction. It is not the controller.

| Responsibility | Owner after integration |
| --- | --- |
| Which providers and models are allowed (zero-cost attestation, free-model allowlist, data-policy attestation) | **Python** (`providers/http_adapters.py`, `cooldowns.py`, `provider_quota.py`) — unchanged, and called *before* the sidecar |
| Which role may use which provider/model | **Python** (`config/agent_roster.json`, `providers/role_routing.py`, `model_allocation.py`) |
| Task ownership, state, checkpoints, permissions | **Python** (`coordinator/*`) |
| Whether a task is complete | **Python** (`coordinator/completion.py`, `merge_gate.py`) |
| HTTP transport to providers, prompts→request mapping, streaming, structured output parsing | **AI SDK sidecar** |
| Retry mechanics at the HTTP level (jitter, Retry-After, per-provider circuit breaker) | **AI SDK sidecar**, reporting classifications the Python side already understands |
| Usage measurement and routing-decision logging | **AI SDK sidecar**, persisted by Python |

The contract that makes this safe: **Python sends an ordered candidate list; the sidecar may only try those candidates, in that order, and must report every attempt.** The sidecar has no ability to add a provider, a model, or a fallback.

---

## 2. Placement

**Decision D1 (recommended): local sidecar process inside the coordinator job.**

```
coordinator-cycle.yml job
├── checkout + python setup + node setup            (existing steps)
├── build/verify packages/ai-runtime (cached)       (new, ~30s warm)
├── start sidecar: node packages/ai-runtime/dist/server.js --port 0 --handshake-file /tmp/ai-runtime.json
├── python -m openfooty_agents.coordinator.production_cycle --cycle
│     └── AiRuntimeClient (stdlib urllib) ──HTTP──▶ sidecar
└── stop sidecar (always)
```

Why not a deployed service: another host is another credential store, another failure domain, another thing to pay for, and it breaks the `$0` constraint. Why not in-process: the SDK is TypeScript; a Python↔Node bridge inside one process is more fragile than a loopback HTTP hop.

Why the sidecar must not be the only path: `AI_RUNTIME=python` keeps the current adapters as the default until parity is measured, and stays as the emergency fallback (`AI_RUNTIME=python` costs nothing and needs no rebuild).

## 3. Package layout

```
packages/ai-runtime/
├── package.json            # "type":"module", engines.node ">=24", pinned deps
├── tsconfig.json
├── src/
│   ├── server.ts           # HTTP surface, handshake file, graceful shutdown
│   ├── core/
│   │   ├── generate.ts     # generateText / Output.object plumbing
│   │   ├── stream.ts       # optional; not required for the control plane
│   │   └── budget.ts       # max tokens, wall clock, request caps
│   ├── providers/
│   │   ├── registry.ts     # name → factory; reads config from env
│   │   ├── google.ts       # @ai-sdk/google
│   │   ├── openai_compatible.ts  # @ai-sdk/openai-compatible (NVIDIA, runcrate, Cloudflare-compatible endpoints)
│   │   └── openrouter.ts   # @openrouter/ai-sdk-provider
│   ├── routing/
│   │   └── router.ts       # candidate walk, task-class policy, decision log
│   ├── fallbacks/
│   │   ├── classify.ts     # maps provider errors → FailureKind (same enum names as routing.py)
│   │   ├── backoff.ts      # Retry-After, jitter, bounded exponential
│   │   └── breaker.ts      # per-provider circuit breaker + cooldown reporting
│   ├── schemas/
│   │   ├── review.ts       # mirrors autonomous_auditor._REVIEW_SCHEMA
│   │   ├── patch.ts        # mirrors code_patch_agent._PATCH_PROPOSAL_RESPONSE_SCHEMA
│   │   ├── plan.ts         # new: task plans
│   │   ├── repository.ts   # new: repository context / analysis
│   │   ├── research.ts     # new: research results
│   │   ├── evidence.ts     # new: test results, findings, handoffs
│   │   └── index.ts
│   ├── tools/
│   │   ├── docs_search.ts  # official documentation research (network, allowlisted hosts)
│   │   └── index.ts        # exports; no filesystem-write tools
│   └── monitoring/
│       ├── usage.ts        # tokens, requests, latency; cost = null when unknown
│       └── log.ts          # redaction + JSON lines
└── test/                   # node --test (same runner as clock/)
```

Workspaces: add `packages/ai-runtime` to npm workspaces **without** adding a root `package.json` dependency on the Python side. `clock/` keeps its own `package.json`. Root `package.json` with `"workspaces": ["clock", "packages/*"]` is acceptable but optional; if added, `npm ci` must not touch Python tooling.

Node version (decision D3): `engines.node: ">=24"`, and change `.github/workflows/tests.yml` from `node-version: "22"` to `"24"`. Rationale is the official support statement quoted above, and it prevents the sidecar from being the only code pinned to an unsupported runtime. `clock/` is unaffected.

## 4. HTTP contract

One endpoint is enough for the control plane. Streaming is deliberately out of scope for v1.

`POST /v1/generate`

```json
{
  "request_id": "uuid",
  "task_class": "patch_proposal | evidence_review | plan | research | classify",
  "role": "engineering",
  "data_class": "public | internal | restricted",
  "candidates": [
    {"provider": "gemini",  "model": "gemini-3.8-flash"},
    {"provider": "nvidia",  "model": "nvidia/nemotron-3.5-lightning-30b-a3b"}
  ],
  "instructions": "server-authored system text",
  "prompt": "untrusted content, delimited",
  "schema": "review | patch | plan | repository | research | evidence | none",
  "budget": {"max_tokens": 4096, "timeout_s": 45, "max_attempts": 2},
  "grounding": false
}
```

```json
{
  "request_id": "uuid",
  "ok": true,
  "provider": "gemini",
  "model": "gemini-3.8-flash",
  "text": "…",
  "json": { "…": "validated against the named schema" },
  "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_usd": null},
  "attempts": [
    {"provider": "nvidia", "model": "…", "outcome": "quota_exhausted", "status": 429, "retry_after_s": 60}
  ],
  "routing": {"task_class": "evidence_review", "candidate_index": 0, "reason": "first_available"},
  "latency_ms": 1234
}
```

Rules:

- `cost_usd` is `null` when unknown. There is no code path that writes `0` for an unmeasured call (this is a correction to `providers/cost_report.py`'s "zero by construction" reporting; that report can keep saying "all configured providers are attested $0", but a per-call cost must be `null`, not `0`).
- A schema-invalid reply returns `ok: false, failure: "invalid_output"` with the parse error; Python then applies the existing single corrective retry (`recovery/structured_output.py` semantics) rather than parsing leniently.
- Provider credentials are read by the sidecar from its own environment (`GEMINI_API_KEY`, `NVIDIA_API_KEY`, …) — the same names the Python adapters use. **Keys never cross the HTTP boundary.** Python passes only `provider` + `model` names it has already authorised.
- `data_class` travels with the request. A provider without an attestation for that class is not in `candidates`; the sidecar refuses a candidate whose provider is missing the needed attestation env var, as a second check.
- Prompt injection boundary: `instructions` is set only by Python, never from repository text. Repository content goes in `prompt` inside explicit delimiters and is labelled as untrusted data.

## 5. Module responsibilities (directive 4.3)

### 5.1 `providers/`

- `registry.ts` maps `gemini → google`, `nvidia|runcrate|cloudflare-compatible → openai_compatible`, `openrouter → openrouter`.
- Initial evaluation targets from Part 4.3: **Google Gemini**, **OpenRouter**, plus the providers already attested in the roster (NVIDIA, Cloudflare, runcrate). No provider is assumed permanently free: the allowlist env vars remain the authority.
- Adding a provider = one factory + one roster entry + one allowlist name. No agent code changes.

### 5.2 `routing/`

Inputs available at call time: `task_class`, `role`, `data_class`, candidate list (already ordered by Python from the roster), remaining task budget, live cooldown state (passed in, or reported back and stored by Python).

Policy:

| Task class | Default tier | Why |
| --- | --- | --- |
| `classify` (failure classification, triage) | cheapest | short, single-token-ish decisions |
| `plan` | mid | needs structure, not depth |
| `patch_proposal` | mid→strong | correctness matters; degrade explicitly |
| `evidence_review` | strongest available, **two lanes for high-risk** | independence is not traded for throughput |
| `research` | mid, grounding preferred | citations matter more than size |

Every decision is logged with `candidate_index` and `reason` (`first_available`, `quota_exhausted`, `rate_limited`, `breaker_open`, `schema_invalid`, `strongest_required_but_unavailable`). Python persists the log line into the task's `usage`/`routing` history. A routing decision that silently weakens a high-risk review must be a *failure*, not a downgrade (this is existing behaviour in `autonomous_auditor.py`; the sidecar must not erode it).

### 5.3 `fallbacks/`

- Classify first, retry second — same status-code-before-text rule as `providers/routing.py`, so both implementations agree. `classify.ts` is unit-tested against the same table as `tests/test_provider_http_adapters.py` uses.
- Bounded: max 2 attempts per provider, max `max_attempts` providers per request, hard wall-clock cap from `budget.timeout_s`.
- `Retry-After` honoured up to a cap; above the cap → cooldown report instead of an inline sleep.
- Circuit breaker per provider: open after N consecutive failures, half-open after a cooldown, closed on success. Reported to Python, which owns the durable cooldown ledger (`state/provider-cooldowns.json`).
- No cross-data-class fallback: a `restricted` request never lands on a provider not attested for `restricted`, even if every other candidate is cooling — it fails closed.
- A failed call never mutates task state; Python writes the checkpoint *before* the call and treats `ok: false` as a classified, resumable event.

### 5.4 `schemas/`

Zod schemas, mirrored from the hand-written JSON schemas already in Python so the two cannot drift:

| Schema | Existing authority | Notes |
| --- | --- | --- |
| `review` | `coordinator/autonomous_auditor._REVIEW_SCHEMA` | decisions, criteria, findings, severities — same enum values |
| `patch` | `providers/code_patch_agent._PATCH_PROPOSAL_RESPONSE_SCHEMA` | unified diff + summary + test descriptions |
| `plan` | new | ordered steps, paths touched, acceptance criteria, risks |
| `repository` | new | language, manifests, build/test commands, CI jobs, deploy config, conventions |
| `research` | new | question, findings with URLs, confidence |
| `evidence` | new | test results, findings, handoff manifests |

Validation rules: reject unknown enum values; require arrays (default `[]` only where the Python parser today defaults `findings` to `[]`); cap string lengths to the same limits the Python parsers enforce (`_MAX_SUMMARY`, `_MAX_CRITERION_CHARS`, …). A schema is never "best-effort parsed".

### 5.5 `tools/`

Only **read-only** tools belong here, and only for the Research role:

- `fetch_docs(url)` — allowlisted hosts (provider docs, `ai-sdk.dev`, language/tooling docs).
- `search_docs(query)` — same allowlist.

Explicitly **not** in the sidecar: file read/write, git, test execution, GitHub write, ledger access, deployment. Those live where they already live (Python + isolated worker + publisher), because giving them to a model-facing process would duplicate the coding agent that OpenHands and the isolated executor already provide (Part 5 constraint) and would move a permission decision into model space.

If a future need is "the model must inspect a repository", the answer is: Python inspects (`recon/scanner.py`), and passes a bounded excerpt in `prompt`.

### 5.6 `monitoring/`

- Per request: provider, model, task class, role, tokens, attempts, latency, outcome, `cost_usd` (`null` if unknown).
- Aggregate per cycle: requests, provider failures by kind, breaker state, routing downgrades, schema rejections.
- Telemetry: **not registered** in v1 (`registerTelemetry` is process-global and turns telemetry on by default once an integration exists). If an OTLP collector is later authorised, register `@ai-sdk/otel` at startup and pass `telemetry: { isEnabled: false }` per call where volume is high.
- Logs are JSON lines with the same redaction as the Python logger; provider keys are never printed, and neither is prompt text above a size cap.

## 6. Cost and quota policy under the new layer

Unchanged, and enforced twice:

1. Python builds `candidates` only from providers that pass `ZERO_COST_CONFIRMATION_ENV`, free-model allowlists and (NVIDIA) `NVIDIA_FREE_DATA_POLICY_CONFIRMED`.
2. The sidecar re-checks the attestation env var for each candidate before dispatch and refuses otherwise.

Additional rules from Part 4.4 that need explicit implementation (they do not exist today for anything except the completion seat):

- `budget` per task (`requests`, `tokens`, `wall_clock_s`) persisted on the task record.
- Daily per-provider request budgets already exist (`provider_quota.py`); the sidecar receives the remaining headroom and must not exceed it.
- Cooldowns survive the sidecar's lifetime: Python persists them; a fresh sidecar starts with the persisted state.
- Unknown cost is `null`, and any report that sums `null` states so rather than printing `$0.00`.

## 7. Testing

| Level | Test | Where |
| --- | --- | --- |
| Schema | Zod accepts the golden review/patch fixtures and rejects each mutation (missing decision, bad severity, non-array findings) | `packages/ai-runtime/test/schemas.test.ts` |
| Classification parity | `classify.ts` and `routing.py` agree on a shared fixture table | shared JSON fixture, both test suites |
| Fault injection | local mock gateway returns 429/403/500/truncated JSON; assert attempt order, backoff bounds, `cost_usd: null`, final `failure` kind | `test/fallbacks.test.ts` |
| Contract | Python `AiRuntimeClient` against the real sidecar with the mock gateway | `tests/test_ai_runtime_client.py` |
| Parity | same prompt → Python adapter and sidecar → both produce schema-valid output for the same fixtures; diff is reported, not auto-accepted | `tests/test_ai_runtime_parity.py` |
| Quota | sidecar refuses a candidate whose attestation env is unset, even if Python sent it | `test/registry.test.ts` |
| No-network | all unit tests use a mock server; the suite passes with network disabled | same as `offline-runtime-acceptance.yml` style |

CI: one new job in `.github/workflows/tests.yml` (`node-version: "24"`, `npm ci --prefix packages/ai-runtime`, `npm test --prefix packages/ai-runtime`). Python suite unchanged.

## 8. Rollout

| Step | Change | Reversible by |
| --- | --- | --- |
| 0 | Land package + tests, sidecar unused | revert commit |
| 1 | `AI_RUNTIME=shadow`: Python calls the sidecar after its own call, logs divergence, never uses the result | env var |
| 2 | `AI_RUNTIME=sidecar` for one low-risk seat (`research` or `classify`) | env var |
| 3 | Expand to `patch_proposal`, then `evidence_review` for non-high-risk only | env var |
| 4 | High-risk dual-lane review on the sidecar — **requires D7/D8 approval** | env var + roster |
| 5 | Retire the duplicated HTTP code in `http_adapters.py` only if parity held for a full release | revert commit |

Rollback is one environment variable because the Python path stays intact. That is the whole reason the sidecar is additive.

## 9. Security review of the integration itself

| Threat | Control |
| --- | --- |
| Sidecar exfiltrates repository content to an un-attested provider | candidate list built by Python; `data_class` gate; allowlisted hosts; no arbitrary `base_url` from request body |
| Sidecar reads secrets it should not | it sees only provider keys from its own env; no GitHub token, no ledger, no checkout path |
| Prompt injection via repository text | `instructions` server-side only; untrusted text delimited and labelled; tools are read-only and host-allowlisted |
| Model output becomes a command | output is schema-validated data; paths/commands never come from model text |
| Sidecar becomes a permission authority | it cannot approve, merge, publish, or transition a task; it returns text |
| Dependency compromise | pinned exact versions + `npm ci` + lockfile committed; no `postinstall` scripts; Dependabot already configured for the repo |
| Runaway spend | free-tier attestations are required in both layers; no paid provider is reachable |

## 10. Effort and sequencing (relative, not calendar)

1. Rename the existing `ai_sdk` provider entry → `ai_gateway` (tiny, removes the naming hazard).
2. Package skeleton + schemas + classification parity + mock-gateway tests.
3. Python `AiRuntimeClient` + shadow mode wiring in `production_cycle` (one call site, behind a flag).
4. Router/candidate walk + breaker, with routing log persisted into the task record (depends on the `usage`/`routing` fields from the ledger evolution).
5. Expand seats by parity evidence.
6. Only then: evaluate `ToolLoopAgent` for the Research seat. Multi-step tool loops are **not** wanted for patch proposal or review, where a single validated JSON reply is the safety property.

## 11. What this plan does not do

- It does not move task state, permissions or completion into the SDK.
- It does not replace OpenHands; coding remains an execution backend behind `ExecutionBackend` (Part 5).
- It does not remove the Python adapters.
- It does not add paid inference, telemetry exporters, or a hosted gateway by default.
