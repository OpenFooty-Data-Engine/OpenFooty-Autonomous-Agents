# Autonomous independent PR auditor

The coordinator's merge-only reconciliation can request a model-backed review and
submit the result through a dedicated GitHub reviewer identity. The reviewer
identity is not a publisher, executor, merge actor, or PR author.

## One-time GitHub setup

Create an Actions secret named `OPENFOOTY_AUDITOR_TOKEN` containing a fine-grained
personal access token for the independent account `CyGhJa002`. Grant access to
the allowlisted target repositories and only the permissions required to read
pull requests and submit pull-request reviews. Do not reuse the publisher,
read-only, central-ledger, or merge token.

Run **Actions → Verify independent auditor credential → Run workflow**. The
workflow must report `CyGhJa002`. It never prints the token. If the identity
does not match, stop and replace the secret.

## Model review policy

- Low-risk PRs receive one review from the configured auditor provider order.
- High-risk PRs require both Cloudflare and Gemini review passes.
- Provider configuration must explicitly confirm zero-cost use; Gemini models
  must be present in `GEMINI_FREE_MODELS`.
- A model finding, malformed response, missing provider, incomplete diff, or
  identity collision prevents approval.
- Reviews are submitted against the exact current PR head. A new commit needs
  a fresh review.

The model review is not the merge authority. The guarded merge gate independently
checks the task-ledger checkpoint, exact-head required checks, tested/published
tree, current reviewer identity, unresolved threads, and branch protection
through GitHub's normal merge API.

## Activation boundaries

The scheduled merge-only workflow remains separate from production task
dispatch. Production dispatch continues to require both existing
owner-controlled enablement variables. The auditor does not bypass branch
protection or approve work authored by the auditor, publisher, or executor.
