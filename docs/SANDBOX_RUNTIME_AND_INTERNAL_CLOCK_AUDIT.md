# Sandbox runtime audit and independent clock design

**Status:** audit completed; clock design proposed; no scheduler or production-dispatch workflow changed by this document.

## Scope

The autonomous execution target under review is only:

- `OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox`

This audit does not propose expanding execution to the football application, data engine, or control-plane repository. The control-plane repository remains the location of trusted coordinator code, configuration, and durable task records; that does not make it an additional execution target.

## Verified sandbox boundaries

1. `config/runtime_policy.json` currently contains one execution repository: the sandbox.
2. `SANDBOX_PROFILE` permits only `tests/test_agent_sandbox.py` as a changed path.
3. `.github/workflows/controlled-sandbox-only-cycle.yml` performs an exact-set preflight: the runtime policy must contain only the sandbox repository. It also checks the independent auditor login, the zero-cost policy, the one-fresh-task limit, and preservation of historical failed/stale task records.
4. The controlled cycle accepts at most one fresh queued task, restricts it to the engineering role and the single approved test path, and retains failed attempts rather than deleting or silently resetting them.
5. The normal coordinator workflow is separately guarded by owner-controlled enablement flags. Its scope depends on the runtime-policy value supplied to that workflow; do not assume a variable or secret value from the checked-in JSON alone. This audit added `require_sandbox_only_policy` and wired it into the unattended production execution path and sandbox review-reconciliation path. The exact-set check now rejects an environment override that adds the app, data engine, or control-plane repository. The runtime scanner and dispatcher, both queue-preflight commands, and production review-checkpoint reconciliation now filter work to the sandbox repository; an out-of-scope queued task or review checkpoint is left untouched rather than being accidentally blocked or settled. The separate control-plane external-PR review/merge workflow remains distinct from sandbox task execution.

## Failure recovery audit

The task scheduler and durable ledger have the following behavior:

- Transient and invalid-output failures consume a bounded attempt and return to the queue until the task's configured maximum (maximum three attempts).
- Provider/GitHub cooldown deferrals do not consume an attempt; the task is re-queued for a later cycle.
- Quota exhaustion, configuration, permission, and unknown failures are blocked rather than retried blindly.
- Expired claims can be recovered; active ownership and path locks prevent a second worker from stealing in-flight work.
- Ledger updates use compare-and-swap semantics. A stale write is not blindly replayed.
- GitHub request-governor cooldowns are persisted in the central ledger branch and remain identity-scoped.

The controlled sandbox workflow contains narrow, explicit recovery for the known zero-attempt configuration block on issue 184. It preserves issue 75 and issue 80 failure history and treats the issue 138 stale evidence checkpoint as immutable. This is safer than broadly reopening all blocked tasks, but it means new configuration/permission blocks still need diagnosis and an explicitly approved recovery path.

**Audit conclusion:** no general retry-budget increase is justified. The production execution boundary is now pinned to the sandbox at policy validation, queue selection, reconnaissance, and dispatch, in addition to the checked-in configuration and controlled-workflow preflight. The main improvement needed for an independent clock is to make wake-ups, retries, and dispatch leases time-aware in durable clock state, while keeping the existing task ledger as the authority for task state.

## Findings deliberately excluded from this sandbox audit

The previously observed silent skip for `mergeable == false` occurs in the external PR-intake/review path configured through `review_intake_repositories`. At the time of this audit that path inventoried only the control-plane repository, so it was excluded from this sandbox-only audit rather than widened as part of it. Sandbox PRs are now registered for independent review explicitly, through the sandbox entry in `review_intake_repositories` in `config/merge_policy.json`, and not as a side effect of this audit.

## Gemini Live: correct responsibility

The repository already has a Gemini Live adapter and a separate allowlist for Live model IDs. Live models are intentionally separated from standard Gemini text-generation models:

- Gemini Live can support bounded interactive coordination and the configured last-resort text-review route.
- The current Live adapter opens a Live session for a request; it does not keep an always-running agent alive or provide a durable timer.
- The Live models are not the primary code-patch generator. The patch-generation route uses the standard text-generation API and a strict unified-diff response contract.
- Gemini Live is not a replacement for the isolated executor, repository checkout, trusted tests, durable task ledger, or PR evidence checks.
- Zero-cost confirmation and the explicit free-model allowlist remain mandatory. No paid fallback, paid overage, or automatic upgrade is permitted.

The clock must therefore be independent of the model. It can call an eligible model when a tick has work to process, but the model must never be treated as the time source or the durable task store.

## Proposed free-tier clock architecture

### Clock plane

Use a small Cloudflare Worker with a Cron Trigger as the wake-up source, plus a SQLite-backed Durable Object as the serialized clock state.

Cloudflare's current documentation lists Workers Cron Triggers and SQLite-backed Durable Objects on the Free plan. Relevant current limits include five Cron Triggers per account, 100,000 Worker requests per day, 10 ms CPU per Free-plan Worker invocation, and a 15-minute maximum wall time for a Cron invocation. Durable Objects have separate free daily request, duration, and SQLite read/write quotas. If a quota is exceeded, operations can fail until the daily reset; the design must fail closed and surface the missed tick.

Official references:
- https://developers.cloudflare.com/workers/configuration/cron-triggers/
- https://developers.cloudflare.com/workers/platform/limits/
- https://developers.cloudflare.com/durable-objects/platform/pricing/

The clock should do only small, bounded operations:

1. Receive the scheduled UTC slot.
2. Derive a deterministic tick ID, for example `sandbox-review:2026-12-11T00:15Z`.
3. Atomically compare it with the last completed/claimed tick.
4. Claim one tick with a short lease; reject duplicate or stale claims.
5. Persist heartbeat, last-success, next-due, retry-after, and last-error metadata.
6. Send one authenticated dispatch signal to the independently hosted executor.
7. Record the dispatch acknowledgement or a bounded retry deadline.

The Durable Object should be the serialized clock state, not a second copy of the task ledger. The GitHub-backed task ledger remains authoritative for tasks, claims, review checkpoints, and completion evidence.

### Execution plane

A Free Worker is not a drop-in host for the existing Python/Docker coordinator. The existing coordinator builds and invokes an isolated Docker worker; Cloudflare's Free Worker CPU budget is too small for that workload. The clock therefore must not claim that it has replaced the runner merely because Cron Triggers are firing.

Before removing GitHub Actions as an execution dependency, choose and acceptance-test a zero-cost execution path that can:
- run the trusted coordinator logic;
- obtain the sandbox checkout without exposing write credentials to untrusted code;
- execute the existing trusted sandbox tests in an isolated environment;
- publish a PR only after the test attestation is validated;
- preserve exact-head independent review and guarded merge evidence.

Do not use a paid Cloudflare Container or any other paid compute service unless the owner explicitly approves it. Do not silently route clock ticks to GitHub `workflow_dispatch`; that would keep GitHub Actions as the execution dependency the clock is meant to remove.

### Recovery and safety requirements

- UTC is the canonical schedule; local display may use EAT (UTC+3).
- A tick ID is unique per scheduled slot. Replaying a tick must be idempotent.
- A lease must be renewed only by its current owner. Expired leases may be reclaimed; live leases may not be stolen.
- A missed tick must be detected on the next wake-up. Catch-up is bounded to prevent a burst of stale work.
- A clock outage must not erase queued work or consume task attempts.
- Model quota exhaustion and executor unavailability defer the tick without weakening the zero-cost policy.
- Clock state contains no API keys, tokens, prompts, model outputs, or repository file contents.
- Every dispatch is restricted to the sandbox target and the approved path.
- Independent review, exact-head checks, publisher identity verification, and guarded merge remain separate gates.
- The clock has a read-only health/status endpoint; mutating or manual-tick endpoints require authentication and replay protection.

## Staged acceptance plan

1. **Audit and design:** this document; no production schedule changed.
2. **Clock core:** implement a deterministic tick/lease state machine with unit tests for duplicate ticks, concurrent claims, lease expiry, restart recovery, missed slots, backoff, and UTC boundaries.
3. **Cloudflare adapter:** implement Cron Trigger + SQLite Durable Object, with a disabled-by-default dispatch target and no GitHub Actions dispatch fallback.
4. **Executor proof:** validate a genuinely free, isolated execution host for the existing Python/Docker lifecycle. If no such host is available, stop at clock-only readiness and keep production dispatch disabled.
5. **Shadow mode:** compare clock ticks against the existing schedule without dispatching tasks; verify no missed/duplicate ticks and no scope expansion.
6. **Owner-approved cutover:** only after the clock and execution acceptance tests pass, switch the scheduler. Keep the old workflow available as an explicitly manual emergency path; do not run two active schedulers against the same queue.

## Clock implementation status

The first clock component is now present under `clock/`:

- `state.js` implements deterministic five-minute UTC slots, unique tick IDs, duplicate suppression, active leases, expired-lease recovery, missed-slot accounting, and bounded exponential retry.
- `worker.js` is the Cloudflare Worker/Durable Object adapter. It persists clock state in the SQLite-backed Durable Object and exposes a read-only `GET /health` endpoint.
- `wrangler.toml` configures a five-minute Cron Trigger and a SQLite-backed Durable Object migration.
- `state.test.js` covers idempotency, concurrency, retries, lease recovery, blocked state, missed slots, and stale settlement. The repository test workflow runs these tests with Node.

The Worker defaults to `CLOCK_MODE=shadow`. In shadow mode it records ticks but dispatches no work. Dispatch mode requires both an HTTPS `CLOCK_EXECUTOR_URL` and `CLOCK_DISPATCH_SECRET`; it sends a fixed sandbox-only payload signed with HMAC-SHA256. It never calls GitHub `workflow_dispatch`.

**This is a source implementation, not a deployed clock.** No Cloudflare deployment, account binding, secret configuration, or executor endpoint has been performed. The current Python/Docker executor still has no independent host.

## Current decision

Proceed with local/CI validation of the clock core and adapter. Keep it in shadow mode until the Worker deployment and independent executor have both been acceptance-tested. Do not alter the existing scheduled workflows, purchase compute, or broaden repository scope. The system is not runner-independent until the execution-plane acceptance test also passes.
