# GitHub API request governance

The merge-reconciliation cycle shares one `GitHubRequestGovernor` across the
central task ledger, publisher/evidence reader, independent auditor client,
and dedicated merge client.

## Controls

- A cycle-wide hard budget of 180 actual HTTP requests. Each identity also
  has its own request cap (primary publisher 50%, secondary publisher 35%,
  auditor 30%, merger 25%, ledger 20%, and other identities 15% of the cycle
  budget); the shared global ceiling still applies across all identities.
  The governor also protects minimum reserves for the primary publisher (20%),
  secondary publisher (10%), auditor (20%), merger (15%), and ledger (10%).
  A role's reserve is released while that identity is in an active cooldown.
  Cache hits do not consume the budget. Exhaustion fails closed; it does not
  silently reset or start another cycle.
- A bounded LRU cache (128 entries) for successful evidence GET responses
  only. Cache keys include the verified logical identity and exact URL.
  Mutable central-ledger and cooldown-state GETs bypass this cache because
  other workflow runs can update those documents concurrently.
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
persist the same cooldown state. The manual workflow grants its short-lived `GITHUB_TOKEN` repository
contents-write permission, while the coordinator code uses it only for the
fixed cooldown-state path on the private `agent-ledger` branch. GitHub's
token permission is repository-scoped, not branch-scoped; the publisher and
dedicated merge tokens remain separate.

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
