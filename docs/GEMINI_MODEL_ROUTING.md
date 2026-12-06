# Gemini dynamic model routing

The shared router is task-aware and only selects model IDs explicitly listed in
`GEMINI_FREE_MODELS`. Verify that each exact model is available on the active
Google AI Studio project Free tier before adding it to that variable. A public
pricing-page free-tier label is not proof of account entitlement.

## Task preferences

- Engineering and evidence review: strongest eligible Flash model first.
- Complex reasoning: strongest eligible reasoning-capable model first.
- Research: strong text model first.
- Classification: lightweight Flash-Lite first.
- Live audio: Gemini Live models only. Live model IDs must never be sent to
  the standard `generateContent` endpoint.

## Quota handling

A model returning HTTP 429 is conservatively marked unavailable until the next
midnight in America/Los_Angeles, the documented Gemini RPD reset boundary.
This avoids repeatedly probing an exhausted model. It may also temporarily
skip a model whose 429 was caused by RPM/TPM; that conservative behavior is
intentional until quota dimensions can be reliably distinguished.

`QuotaLedger` stores state in an atomic JSON file. Production workers that
run on ephemeral machines must place this file on shared durable storage or
replace the ledger with a shared database/ledger implementation. A per-run
temporary filesystem is not sufficient to remember exhausted models across
runs.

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
