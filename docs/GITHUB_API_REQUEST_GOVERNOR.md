# GitHub API request governance

The merge-reconciliation cycle shares one `GitHubRequestGovernor` across the
central task ledger, publisher/evidence reader, independent auditor client,
and dedicated merge client.

## Controls

- A cycle-wide hard budget of 180 actual HTTP requests. Cache hits do not
  consume the budget. Exhaustion fails closed; it does not silently reset or
  start another cycle.
- A bounded LRU cache (128 entries) for successful GET responses only.
  Cache keys include the verified logical identity and exact URL.
- Any attempted mutation invalidates the shared cache. This includes ledger
  compare-and-swap writes, PR comments, reviewer requests, PR state changes,
  and merge operations.
- The final evidence collection before merge clears the cache and performs
  fresh reads. Ruleset preflight is also performed after cache invalidation.
  Cached evidence can never satisfy the final merge check.
- GitHub `Retry-After` and primary rate-limit reset headers create a
  cooldown for the affected identity. The coordinator defers instead of
  sleeping in a hosted runner or repeatedly probing the exhausted identity.
- Cooldowns are identity-scoped, while the request budget is shared. A
  verified `jacksonader003-ship-it` primary may fail over to the verified
  `Cyber-Ghorst` secondary only on an explicit rate-limit response. A
  secondary request is not blocked by the primary account's cooldown.
- The merge credential remains a distinct identity and is never used for
  read-side evidence, publisher operations, or independent review.
- Safe metrics are emitted with reconciliation results: request count,
  remaining budget, cache hits/entries/invalidations, cooldown deferrals,
  rate-limit events, and budget exhaustion.

## Boundaries

The cache exists only in memory for one coordinator cycle. It is never shared
between workflow runs, repositories, or processes. No response bodies,
tokens, or raw authorization headers are included in metrics. No live quota is
exhausted to test failover; unit tests simulate the relevant GitHub responses.

A request-budget or cooldown failure blocks the affected reconciliation
rather than relaxing any review, evidence, or merge requirement. The scheduled
recovery cycle remains the retry mechanism after the provider's stated wait
window.
