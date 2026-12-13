# Gemini dynamic model routing

The shared router is task-aware and only selects model IDs explicitly listed in
`GEMINI_FREE_MODELS`. The current candidate catalogue is based on Google's published model IDs; verify that each exact model is available on the active
Google AI Studio project Free tier before adding it to that variable. A public
pricing-page free-tier label is not proof of account entitlement.

## Task preferences

- Engineering and evidence review: strongest eligible Flash model first.
- Complex reasoning: strongest eligible reasoning-capable model first.
- Research: strong text model first.
- Classification: lightweight Flash-Lite first.
- Completion investigation: grounded Flash models first (`gemini-3.8-flash`),
  then `gemini-3.6-flash`, then Gemma. Gemma is excluded when grounding is
  required because it does not support the Google Search tool.
- Live audio: Gemini Live models only. Live model IDs must never be sent to
  the standard `generateContent` endpoint.

The text candidate list includes Gemini 3.8 Flash, Gemini 3.6 Flash, Gemma 4 31B IT, Gemma 4 26B A4B IT, Gemini 3.1 Flash-Lite, and Gemini 2.5 Flash-Lite. Gemma 4 models are lower-priority fallbacks behind the stronger Flash models for engineering/reasoning, and are available on the Gemini API Free tier. Live models remain separate and are never sent through `generateContent`.

## Entries in the owner's configured list that are not text-generation candidates

- `gemini-4-live`, `gemini-3.8-live`, and `gemini-3.8-live-extended-thinking`: valid Live API models with Free-tier input/output pricing listed by Google. The optional text-mode adapter is in `openfooty_agents.providers.live_api`; it is only selected for the `live_audio` profile and never enters ordinary `generateContent` fallback. Gemini 4 Live's published Free-tier limits currently show RPM not set, TPM 65,000, and RPD not set. This means no published request-per-minute or request-per-day cap in that table, not infinite token throughput: the 65,000 TPM limit still applies, active project limits take precedence, and Google notes actual capacity can vary. Check the active project’s model-specific rate limits in AI Studio. Gemini 4 Live is the current preferred model and replaces Gemini 3.8 Live and 3.8 Live Extended Thinking.
- `gemini-embedding-001` and `gemini-embedding-2`: embedding models, not text-generation models. Gemini's pricing page lists free standard input, but they require a dedicated embedding adapter and task profile.
- `antigravity-preview-09-2026`: a managed-agent identifier for the Interactions API, not a `generateContent` model ID.
- `lyria-realtime-exp`: specialized real-time music-generation model, not a coding/reasoning text model.
- `gemini-4-hydrogen` and `gemini-decision-1`: excluded from automatic selection until their exact Gemini Developer API model IDs, supported methods, and project-specific Free-tier eligibility are verified. A model name in a variable is not proof that the Developer API can call it for free.

The router intentionally does not reinterpret specialized IDs as ordinary text models.

## Optional Gemini Live text adapter

Install the optional SDK dependency with `pip install -r requirements-live.txt`.
Call `await generate_live_text(prompt)` from an asynchronous runtime. The
adapter uses the Live API's WebSocket session with text input and text output,
requires both `GEMINI_API_KEY` and `GEMINI_ZERO_COST_CONFIRMED=true`, and
selects only a Live model present in `GEMINI_FREE_MODELS`. It fails closed on
missing credentials, missing zero-cost confirmation, invalid model selection,
rate limits, timeouts, and empty responses. It does not fall back to
`generateContent` or a paid provider.

This adapter is intended for interactive coordinator/operator dialogue
and real-time status conversations. Gemini 4 Live does not support code
execution, so it is not the engineering agent's primary patch-generation model.
It is also used as a bounded last-resort text-review route for the independent
PR auditor after a fresh transient failure or model-specific 404 from the
standard Gemini evidence-review route. Only Live IDs in the owner's free-model
allowlist are considered. The auditor validates the same strict JSON review
schema and keeps Gemini Live within the Gemini provider lane; it never replaces
the independent Cloudflare pass required for high-risk PRs.

Production Live review calls use the shared GitHub-backed Gemini quota ledger.
Transient failures receive short per-model cooldowns; a 429 without a usable
retry-after is conservatively cooled until the Pacific daily reset. Previously
persisted cooldowns are not bypassed by the fallback.

For AI data completion, Live is an operator-only, on-demand comparison route
(`python -m openfooty_agents.execution.completion_live_cli item.json`). The
scheduled batch always uses `completion_investigation` with `generateContent`
and Google Search grounding. Live is never added to the roster's scheduled
route or dispatched by the coordinator. See
[`COMPLETION_SPECIALIST.md`](COMPLETION_SPECIALIST.md).


## Quota handling

HTTP 429 responses are inspected for quota metadata and the standard
`Retry-After` header without exposing provider error bodies or credentials.
An explicitly identified per-day/RPD limit is cooled down until midnight in
America/Los_Angeles. Other 429s use the provider's retry delay, or 60 seconds
when absent, capped at one hour. This prevents a short RPM/TPM limit from
silencing a model for the rest of the day.

`QuotaLedger` supports local JSON for isolated tests. Production task-aware
Gemini calls use `GitHubQuotaLedger`, which stores cooldowns in the private
central repository on the `agent-ledger` branch using GitHub Contents SHA
compare-and-swap updates. Conflicts are reloaded and merged; no ephemeral
runner filesystem is used for production cooldown state. The runtime therefore
needs a narrowly scoped `GITHUB_TOKEN` with Contents read/write permission on
the central repository. Never expose that token in logs or chat.

## Free-only guardrails

- No paid model is eligible unless the owner explicitly adds it to the free
  allowlist after checking the active account.
- Existing provider zero-cost confirmation remains mandatory.
- No automatic paid fallback, billing upgrade, or paid overage.
- If every eligible model is exhausted, the task fails closed for coordinator
  rescheduling after quota reset or routing to another independently verified
  free provider.
- Gemini's daily request quota resets at midnight Pacific time; account/model
  limits are displayed in AI Studio and may change.

See https://ai.google.dev/gemini-api/docs/rate-limits and
https://ai.google.dev/gemini-api/docs/pricing.
