# Temporary Gemini Live reviewer fallback

## Purpose

The independent reviewer currently has two configured lanes: Cloudflare and
Gemini. When either lane is unavailable, the reviewer may temporarily use the
separate Gemini Live API text endpoint so review work can continue.

## Routing behavior

- Cloudflare transient, cooldown, quota, configuration, permission, or
  invalid-output failures may fall back to Gemini Live.
- Gemini text transient, transient cooldown, quota, invalid-output, selected
  endpoint-configuration failures, and malformed review output may fall back
  to Gemini Live.
- Refusals and unknown failures do not bypass to another endpoint.
- The Live adapter must still pass its own model allowlist, quota-ledger,
  cooldown, API credential, and explicit zero-cost confirmation checks.
- If all eligible Live models are unavailable or quota-limited, review fails
  closed. The system does not approve, submit a partial review, or merge.

## Independence disclosure

Gemini Live is another API surface of Google, not an independent model
provider. If it fills the Cloudflare lane, the high-risk review may contain
two Google model passes. The submitted review explicitly labels the pass as
`gemini_live` and includes a temporary degraded-independence notice. The
structured result sets `independence_degraded=true`.

This temporary exception is a continuity measure, not a claim of two-provider
independence. Exact-head binding, separate reviewer credentials, review
identity checks, all-findings-must-pass behavior, CI gates, and guarded merge
checks remain in force.

## Reversal

Set `GEMINI_LIVE_REVIEW_FALLBACK_ENABLED=false` to disable this fallback
without changing provider code. The default is enabled while this temporary
policy is in effect. Remove this exception once a reliable independent
reviewer fallback is available.
