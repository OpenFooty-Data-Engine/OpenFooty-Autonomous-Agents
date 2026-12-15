# Autonomous independent PR auditor

The merge-only reconciliation workflow uses a dedicated GitHub reviewer identity
and model-backed review. This reviewer is separate from the task publisher,
executor, central ledger writer, and merge actor.

## Required one-time setup

For fully automatic approval of new PRs, create an Actions secret named
`OPENFOOTY_AUDITOR_TOKEN` using a fine-grained GitHub token for the independent
account `CyGhJa002`. Grant it access to every repository listed in
`review_intake_repositories` in `config/merge_policy.json`
and only the permissions needed to read pull requests and submit pull-request
reviews. Do not reuse the publisher, read-only, central-ledger, or merge token.

Then run **Actions → Verify required independent auditor credential → Run workflow**.
It must report `CyGhJa002`. Missing or mismatched credentials fail the
verification workflow. The token is never printed or persisted.

Without this secret, the merge-only workflow may merge a PR that already has a
real exact-head approval from `CyGhJa002`, but it cannot automatically approve
new PRs. It never treats a missing credential or an unverified App as approval.

The repository's available GitHub App installations do not currently establish
an installed independent-auditor App, so the system does not assume one exists.
It will not silently delegate approval to an unverified bot identity.

## Model review policy

- Low-risk PRs receive one review from the configured auditor provider order.
- High-risk PRs require both Cloudflare and Gemini review passes.
- Provider configuration must explicitly confirm zero-cost use; Gemini models
  must be present in `GEMINI_FREE_MODELS`.
- A model finding, malformed response, missing provider, incomplete diff, or
  identity collision prevents approval.
- Reviews are submitted against the exact current PR head. A new commit needs
  a fresh review.
- If the standard Gemini text-review route fails with a transient service failure or a model-specific 404, the auditor may try the owner-allowlisted Gemini Live text models in bounded order through the separately configured adapter. This is still the Gemini provider lane, not a second independent reviewer.
- The Live fallback is allowed only for the exact models in the owner's `GEMINI_FREE_MODELS` allowlist and only when zero-cost use is explicitly confirmed. A 429 from the standard Gemini text route, permission/authentication errors, refusals, and unknown failures do not trigger it. If a Live candidate itself returns 429, that model is cooled in the shared ledger before the next allowlisted Live candidate is considered.
- Live output is parsed through the same strict review schema. Invalid or incomplete JSON fails closed. High-risk reviews still require both Cloudflare and Gemini passes; Live can only satisfy the Gemini pass.
- Live is available to the Cloudflare and Gemini lanes only. A distinct provider such as NVIDIA exists to be a different reviewer, so its lane never borrows a Google endpoint: doing so would satisfy an independence check with the provider it was meant to be independent from.
- When a lane reports a failure belonging to another provider, the auditor's failure code names both (`<lane>_via_<provider>_<kind>`), so a rescued or misrouted attempt cannot read as the primary provider failing twice.

The model review is not the merge authority. The guarded merge gate separately
checks the task-ledger checkpoint, exact-head required checks, tested/published
tree, reviewer identity, unresolved threads, and GitHub's normal merge API.

## Activation boundaries

The scheduled merge-only workflow is separate from production task dispatch.
Production dispatch continues to require both existing owner-controlled
enablement variables. The auditor cannot approve work authored by the auditor,
publisher, or executor, and cannot bypass branch protection.
