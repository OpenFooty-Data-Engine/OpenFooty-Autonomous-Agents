# Safe unattended merge gate

## Implementation status

The repository now contains three connected runtime components:

- `merge_gate.py`: pure, fail-closed decision evaluator.
- `github_merge_runtime.py`: live GitHub evidence collector, PR-timeline audit writer, and guarded merge executor.
- `.github/workflows/guarded-merge-gate.yml`: manual-only diagnostic workflow. It defaults to dry-run and requires a separate boolean execution input.
- `production_cycle.py`: after review reconciliation, scans retained task checkpoints and invokes the same guarded merge evaluator. It can request execution only when owner policy explicitly enables merging and sets `dry_run=false`.

Both the example policy and the active `config/merge_policy.json` start with `enabled=false` and `dry_run=true`. The active file contains placeholder reviewer identities and cannot be activated until the owner replaces them. This is intentional.

## Six safeguards

1. **Independent exact-head approval:** approval must come from a trusted auditor allowlist, not the PR author or task executor, and must reference the current PR head SHA. The latest review by each reviewer is authoritative.
2. **Exact-head CI:** every configured required check must be present, completed, successful, and tied to the current head SHA. The collector also verifies that a pull-request workflow run for that exact head records the PR's current base SHA. A high-risk pull request additionally needs every check on the head to be complete. The one exception is a non-required check that never left the queue: after `max_queued_check_wait_minutes` (default 45) it stops counting as missing evidence and appears in the audit as a queued-check timeout. A required check, and any check that reports a conclusion, is never tolerated.
3. **Review hygiene:** unresolved GraphQL review threads and any latest `CHANGES_REQUESTED` decision block eligibility. A new commit changes the head SHA and invalidates previous evidence.
4. **Owner sign-off:** workflow, configuration, migration, secret/credential, and explicitly classified paths require a separate owner approval on the exact head.
5. **Dry-run and opt-in:** policy must explicitly set `enabled=true` and `dry_run=false`, and the workflow must be dispatched with `execute=true`. Either missing condition blocks execution. No production dispatch gate is changed.
6. **Durable audit:** each distinct evidence decision is appended as a secret-free, machine-readable PR timeline comment. The audit includes decision reasons, policy version, head SHA, reviewer identities, and required check names. Repeated identical evidence is deduplicated by deterministic audit ID.

## Runtime behavior

The collector reads PR metadata, commit tree, check runs, pull-request workflow runs, paginated reviews, GraphQL review-thread resolution state, paginated changed files, and the existing CAS-backed central task ledger. It finds exactly one awaiting-review task whose encoded ReviewCheckpoint matches the target repository and PR. It compares the ledger's tested base/tree SHAs, required-check list, auditor allowlist and owner-signoff policy with live GitHub evidence and owner merge policy. It also requires OPENFOOTY_TASK_EXECUTOR_LOGIN as an Actions variable. Missing, duplicate or mismatched ledger checkpoint/identity evidence blocks eligibility.

Before an eligible merge, the executor collects all evidence again, writes the refreshed audit record, and stops if anything changed or no longer passes. The final merge request uses GitHub's normal merge endpoint with the exact current head SHA; GitHub rejects a moved head. Branch protection is not bypassed.

Run a dry-run manually through **Actions → Guarded merge gate → Run workflow**, supplying the target repository and PR number, leaving `execute=false`.

## Owner configuration before activation

1. Edit `config/merge_policy.json` as an owner-controlled file; do not allow task agents to modify it.
2. Replace placeholder auditor and owner GitHub logins with independently trusted accounts.
3. Verify required check names for every allowed repository.
4. Ensure the workflow token has read access to the central agent-ledger branch and the target repository. For cross-repository use, configure the narrowly scoped OPENFOOTY_MERGE_TOKEN Actions secret; otherwise the workflow's repository-scoped token may not have access.
5. Configure OPENFOOTY_TASK_EXECUTOR_LOGIN from the coordinator identity.
6. Keep enabled=false and dry_run=true until both a low-risk eligible-PR acceptance test and a high-risk rejection test have passed.

The diagnostic workflow is manual-only. The ordinary coordinator cycle now invokes the guarded evaluator after exact-head review reconciliation. Scheduled coordinator execution still remains behind the two existing owner-controlled production-dispatch interlocks. The merge policy remains disabled/dry-run by default, so no automatic merge occurs until the owner explicitly configures trusted identities, check names, credentials, and the opt-in after low-risk/high-risk acceptance tests.
