# Architecture decisions

Decided by the operator's delegate on 2026-12-26 against [current-state-audit.md](current-state-audit.md)
and [target-architecture.md](target-architecture.md). Each decision is reversible
by the mechanism named with it; none of them changes a permission boundary on its own.

| # | Decision | Choice | Reversal |
| --- | --- | --- | --- |
| D1 | Where the AI SDK layer runs | Local Node sidecar inside the coordinator job, addressed over loopback; Python adapters stay the fallback backend | `AI_RUNTIME=python` |
| D2 | Package layout | Additive `packages/ai-runtime/` with its own `package.json`; `clock/` untouched | delete the directory |
| D3 | Node version | Node 24 LTS for `packages/ai-runtime/` and the CI job that runs it. AI SDK 7 requires `>=22`, Node 22 left maintenance on 2026-04-30. The existing `clock/` tests keep their current runtime until their own upgrade is reviewed | revert the workflow line |
| D4 | Repository registry scope | Seed `config/repositories.json` from today's allowlists with no permission change. Unrelated repositories are added only after the registry lands and a dry-run repository passes inspection | revert the config |
| D5 | Ledger evolution | Per-task records plus a bounded index, after the failure taxonomy below. The single document is kept read-only for one release | reader falls back to the old blob |
| D6 | Alert surface | Keep per-event issues for tasks (they are per-task evidence) and close superseded per-run workflow alerts automatically. A rolling per-repository status issue comes with the operator surface | delete the cleanup call |
| D7 | Cost policy | Unchanged: `maximum_spend: 0`, free-tier attestations required, unknown cost recorded as `null` | n/a |
| D8 | Merge authority | Human merge for every repository outside OpenFooty. Existing OpenFooty merge policy is unchanged | policy file |
| D9 | Football completion seat | Stays scheduled here for now; moving it to a project profile is deferred until the registry exists, because the seat is a project concern, not a platform one | n/a |

## Scope of the first implementation unit

Delivered with this decision record (`feature/failure-taxonomy-and-alert-lifecycle`):

- **A failure vocabulary** (`openfooty_agents/coordinator/failures.py`) shared by the
  scheduler, ledger, reviewer, audit and monitor, so a class is written where the
  failure is known rather than inferred from English later.
- **`failure_class` on the task record**, persisted through the ledger, backward
  compatible with records written before this change.
- **Classes at the review settlement sites** that produced 106 of the 150 terminal
  failures in the live ledger: `evidence_stale`, `base_moved`, `pull_request_closed`.
- **Lease expiry** records `lease_expired`.
- **`ledger_audit`** prefers the stored class and gains the reason prefixes that were
  previously unclassified (`evidence_unproven`, `base_descent_mismatch`).
- **Alerts** carry the failure class, and per-run coordinator alerts close once a
  later run succeeds, so a red run stops leaving a permanent issue.

Deliberately not in this unit (sequenced next, per the checklist):

- Per-task ledger records and archival (D5) — it needs a migration window and its own
  parity proof; mixing it with a semantic change would make both hard to review.
- Dead-letter status — the vocabulary and the persisted class are the prerequisite.
- The repository registry (D4) and the AI SDK sidecar (D1–D3).
