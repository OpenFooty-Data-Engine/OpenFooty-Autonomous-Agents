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

The text candidate list includes Gemini 3.8 Flash, Gemini 3.6 Flash, Gemini 3.1 Flash-Lite, and Gemini 2.5 Flash-Lite. Gemini 3.1 Pro Preview is deliberately excluded because Google's pricing page lists no Free-tier access for it. Live models remain separate and are never sent through `generateContent`.
- Live audio: Gemini Live models only. Live model IDs must never be sent to
  the standard `generateContent` endpoint.

## Quota handling

A model returning HTTP 429 is currently conservatively marked unavailable until the next
midnight in America/Los_Angeles, the documented Gemini RPD reset boundary.
This avoids repeatedly probing an exhausted model. It may also temporarily
skip a model whose 429 was caused by RPM/TPM; finer-grained retry-after and
quota-dimension parsing remains a follow-up hardening item.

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
