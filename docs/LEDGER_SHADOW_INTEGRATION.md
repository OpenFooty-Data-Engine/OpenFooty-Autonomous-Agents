# Read-only ledger shadow integration

**Status:** Implemented on an isolated PR branch; not deployed or activated.

## Scope

The Worker can optionally perform one read-only observation of the central durable task ledger during a clock tick when all of these are true:

- `CLOCK_MODE=shadow`;
- `LEDGER_SHADOW_READ_ENABLED=true`;
- `LEDGER_READ_TOKEN` is configured as a GitHub token with Contents read permission only.

The reader is fixed to:

- Repository: `OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents`
- Branch: `agent-ledger`
- Path: `state/task-ledger.json`

The reader performs a single GitHub Contents API GET. It has no PUT, save, mutation, claim, lease-renewal, checkpoint, completion, or dispatch operation. It validates the Python-compatible ledger schema and returns aggregate counts only; task titles, IDs, paths, checkpoints, errors, claims, token values, and API response bodies are not returned.

## Fail-closed behavior

- If the opt-in flag is absent or false, the Worker does not contact GitHub.
- If the read token is absent, the reader returns `disabled`.
- Rate limits, access failures, malformed API responses, oversized responses, and invalid ledger schema return bounded reason codes.
- A shadow read failure does not convert a shadow tick into a dispatch attempt.
- The `CLOCK_MODE=dispatch` path does not call the shadow reader.
- No credential other than a read-only ledger token is accepted by this code path.

## Verification

`clock/coordinator/shadow.test.js` covers opt-out behavior, fixed repository/branch/path, GET-only behavior, aggregate-only output, rate-limit classification, and invalid ledger content. The standard Node 22 test workflow runs these tests.

## Activation boundary

This PR does not modify `clock/wrangler.toml`, the cron expression, any deferred scheduled run, Cloudflare secrets, deployment configuration, or production flags. It does not deploy the Worker or activate the shadow read. A later, separately approved configuration step may set the opt-in variable and read-only token after repository visibility and credential scope are reconciled. No production dispatch or task mutation is part of this milestone.
