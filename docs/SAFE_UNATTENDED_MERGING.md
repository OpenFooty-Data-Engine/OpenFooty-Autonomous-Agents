# Safe unattended merge gate

## Current implementation state

The merge decision evaluator is deliberately **dry-run only**. It does not call GitHub's merge endpoint and cannot merge a pull request. The default owner policy is disabled. This is intentional until a separately reviewed evidence collector, durable audit writer, and guarded executor are integrated and the owner explicitly opts in.

## Six safeguards

1. **Independent exact-head approval:** approval must come from a trusted auditor allowlist, not the PR author or task executor, and must reference the current PR head SHA. The latest review by each reviewer is authoritative.
2. **Exact-head CI:** every configured required check must be present, completed, successful, and tied to the current head SHA. Pending, skipped, neutral, cancelled, failed, missing, or stale checks do not pass.
3. **Review hygiene:** unresolved review threads and any latest `CHANGES_REQUESTED` decision block eligibility. A new commit changes the head SHA and invalidates the previous approval/check evidence.
4. **Owner sign-off:** workflow, configuration, migration, secret/credential, and explicitly classified paths require a separate owner approval on the exact head. Owner approval is not inferred from labels, author identity, or a comment.
5. **Dry-run and opt-in:** the policy template sets `enabled=false` and `dry_run=true`. Repository, base branch, required checks, reviewer identities, merge method, and policy version are explicit. Production dispatch gates are outside this feature and must not be changed.
6. **Audit record:** each evaluation can be serialized as secret-free JSON with a deterministic audit ID, decision reasons, policy version, head SHA, auditor, owner, and required check names. Persisting this record to the durable ledger/PR timeline is a separate integration requirement and is not claimed complete here.

## Fail-closed constraints

- Only explicitly allowlisted repositories and base branches are eligible.
- The review checkpoint must match repository, PR number, current head SHA, and policy version.
- The tested base SHA and tree must match the published PR's base and tree.
- Branch protection is never bypassed. Any future executor must use GitHub's normal merge API with `expected_head_sha`, re-fetch evidence immediately before merging, and stop on a conflict or changed head.
- No credentials or secret values belong in the audit record.
- The policy template is illustrative. Replace placeholder reviewer/owner identities and verify each repository's actual required check names before use.

## Remaining activation work

The evaluator and regression tests do not themselves provide unattended merge execution. Before enabling that capability, integrate live GitHub evidence collection (including changed files and resolved thread state), durable audit persistence, an owner-controlled opt-in, and a separately reviewed executor that calls the normal merge API with the exact expected head SHA. Then run a controlled eligible low-risk PR test and a high-risk PR rejection test. Until those acceptance tests pass, keep unattended merging disabled and preserve normal manual merge controls.
