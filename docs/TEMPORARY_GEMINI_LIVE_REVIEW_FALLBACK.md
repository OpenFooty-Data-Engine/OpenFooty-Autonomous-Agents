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


## Human-reviewed and manually merged pull requests

Manual review and manual merge are valid completion paths. They are not workflow failures, provider failures, or reasons to retry a completed PR.

- A human approval is recorded as a normal GitHub review and remains subject to exact-head binding. If the PR head changes after approval, the approval is stale and a new review is required.
- A PR that GitHub confirms is already merged is a terminal `already_merged` outcome for merge reconciliation. The automation must not request another review, attempt another merge, or classify the completed merge as an error.
- Task-ledger completion still verifies the recorded repository, PR number, tested base/tree, published tree, exact PR head, and required checks. Manual action does not waive evidence integrity or branch protection.
- If a merged PR lacks required exact-head evidence, it is surfaced for operator reconciliation; it must not be silently marked complete or automatically reopened.
- Automated review/merge and human review/merge are reported as distinct outcome sources. The absence of automation is not itself a failure when the human path completed successfully.
