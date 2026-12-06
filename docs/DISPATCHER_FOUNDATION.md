# Dispatcher foundation

The coordinator now has a single-task dispatch function in
`openfooty_agents.coordinator.worker`. It:

1. Loads the private GitHub-backed ledger.
2. Recovers expired task leases.
3. Selects at most one queued task whose dependencies are complete and whose
   exact-target reconnaissance digest is present.
4. Claims and persists the task before invoking an injected executor.
5. Reloads the ledger and checks claim ownership before settling the result.
6. Requeues bounded transient/invalid-output failures, blocks quota,
   configuration, permission and unknown failures, and records terminal success.
7. Uses compare-and-swap writes and never blindly retries a conflicting save.

## Not yet production dispatch

The executor is intentionally injected. This module does not yet call Gemini,
Cloudflare Workers AI, NVIDIA, Groq or Z.ai. Provider-specific HTTP adapters,
credential/endpoint validation, quota-aware selection and a production workflow
that supplies the executor remain required before autonomous model execution
can be enabled.

The worker must run in the central private repository with the shared
`openfooty-central-task-ledger` concurrency group and
`cancel-in-progress: false`. A worker run should use a lease longer than the
provider request timeout. Long-running execution can use `LeaseHeartbeatExecutor` from
`openfooty_agents.coordinator.worker` to run a background heartbeat while the
injected executor is active. It periodically reloads the ledger, renews only the
same owner's still-live claim, and persists with the exact loaded blob SHA. It
stops and joins the heartbeat thread before task settlement, preventing a
heartbeat write from racing the final result write. A heartbeat/CAS failure
invalidates the executor's result; the worker does not mark that task complete.
The underlying `renew_claim` primitive cannot resurrect an expired claim. The
caller must still serialize ledger writers with the documented Actions
concurrency group; conflicts are surfaced, never blindly retried.

Tests cover success, bounded transient retry, quota blocking, missing
reconnaissance, secret-safe exception handling, live heartbeat renewal and
failure-safe settlement.
