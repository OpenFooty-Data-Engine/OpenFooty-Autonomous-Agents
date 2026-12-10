# GitHub API request governance

The merge-reconciliation cycle shares one `GitHubRequestGovernor` across the
central task ledger, publisher/evidence reader, independent auditor client,
and dedicated merge client.

## Controls

- A cycle-wide hard budget of 180 actual HTTP requests. Cache hits do not
  consume the budget. Exhaustion fails closed; it does not silently reset or
  start another cycle.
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

The response cache exists only in memory for one coordinator cycle. Only
small identity labels and reset deadlines persist between workflow runs; no
response bodies,
tokens, or raw authorization headers are included in metrics. No live quota is
exhausted to test failover; unit tests simulate the relevant GitHub responses.

A request-budget or cooldown failure blocks the affected reconciliation
rather than relaxing any review, evidence, or merge requirement. The scheduled
recovery cycle remains the retry mechanism after the provider's stated wait
window.

## Post-merge identity verification

After this change is merged, run the manual **Read-only publisher identity
diagnostics** workflow once from GitHub Actions with both confirmation inputs
checked. It calls only `GET /user` for the primary
(`jacksonader003-ship-it`) and secondary (`Cyber-Ghorst`) publisher
credentials, verifies the returned logins, and reports rate-limit metadata.
It performs no repository writes and does not deliberately consume quota.
