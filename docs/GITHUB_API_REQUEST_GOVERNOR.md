# GitHub API request governance

The merge-reconciliation cycle shares one `GitHubRequestGovernor` across the
central task ledger, publisher/evidence reader, independent auditor client,
and dedicated merge client.

## Controls

- A cycle-wide hard budget of 180 actual HTTP requests. Cache hits do not
  consume the budget. Exhaustion fails closed; it does not silently reset or
  start another cycle.
- A bounded LRU cache (128 entries) for successful, read-only evidence GET
  responses only. Cache keys include the verified logical identity and exact
  URL. Central task-ledger and cooldown-state reads are never cached because
  concurrent workflow runs can mutate them; these reads still consume the
  shared request budget.
- Per-identity request ceilings (primary publisher 50%, secondary publisher
  35%, auditor 30%, merger 25%, ledger 20%, other identities 15% of the cycle
  budget) and protected minimum reserves (20%, 10%, 20%, 15%, and 10%,
  respectively) prevent one client from exhausting the entire cycle budget.
  Unused reserves are released after a role consumes its reserved minimum or
  while its verified identity is in cooldown, allowing the healthy secondary
  publisher to recover capacity after primary rate limiting.
- Any attempted mutation invalidates the shared cache. This includes ledger
  compare-and-swap writes, PR comments, reviewer requests, PR state changes,
  and merge operations.
- The final evidence collection before merge clears the cache and performs
  fresh reads. Ruleset preflight is also performed after cache invalidation.
  Cached evidence can never satisfy the final merge check.
- GitHub `Retry-After` and primary rate-limit reset headers create a
  cooldown for the affected identity. Cooldown deadlines are CAS-persisted in
  `state/github-api-cooldowns.json` on the private `agent-ledger` branch, so
  later scheduled runs restore the deadline and avoid probing that identity
  before reset. The coordinator defers instead of sleeping in a hosted runner.
- Cooldowns are identity-scoped, while the request budget is shared. A
  verified `jacksonader003-ship-it` primary may fail over to the verified
  `Cyber-Ghorst` secondary only on an explicit rate-limit response. A
  secondary request is not blocked by the primary account's cooldown.
- Reconciliation fails closed before publisher/auditor/merge probes if the
  persisted cooldown document cannot be restored or has an unsupported schema;
  a missing first-run document is treated as an empty, valid state.
- The merge credential remains a distinct identity and is never used for
  read-side evidence, publisher operations, or independent review. Publisher
  credentials are never used as a merge fallback; a failed dedicated merge
  request blocks safely and leaves the PR open.
- Safe metrics are emitted with reconciliation results: total and per-identity
  request counts, last observed remaining/reset/Retry-After headers, cache
  hits/entries/invalidations, cooldown deferrals, publisher failover identities,
  rate-limit events, and budget exhaustion.

## Boundaries

Both the scheduled coordinator and the manual guarded-merge CLI load and
persist the same cooldown state. The manual workflow grants its short-lived
`GITHUB_TOKEN` repository contents-write permission; coordinator code uses
it only for the fixed cooldown-state path on the private `agent-ledger`
branch. GitHub token permissions are repository-scoped, not branch-scoped.
Publisher and dedicated merge credentials remain separate.

The response cache exists only in memory for one coordinator cycle. Only
small identity labels and reset deadlines persist between workflow runs; no
response bodies,
tokens, or raw authorization headers are included in metrics. No live quota is
exhausted to test failover; unit tests simulate the relevant GitHub responses.

A request-budget or cooldown failure blocks the affected reconciliation
rather than relaxing any review, evidence, or merge requirement. The scheduled
recovery cycle remains the retry mechanism after the provider's stated wait
window.


## Scheduled recovery caveat

The reconciliation workflow keeps a 15-minute cadence but uses the offset
minutes `7,22,37,52` to avoid the start-of-hour congestion called out in
GitHub's Actions documentation. GitHub schedule events are best-effort: under
high load they may be delayed or dropped. The workflow remains manually
dispatchable, and its run history should be monitored; this cron adjustment
reduces risk but is not an exactly-once or strict-SLA guarantee. If a strict
deadline is required, add an independently operated external scheduler that
dispatches the same idempotent workflow, rather than increasing GitHub API
polling from inside the workflow.
