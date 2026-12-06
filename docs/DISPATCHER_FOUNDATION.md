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
provider request timeout. Long-running execution must call the new `renew_claim` primitive from a
heartbeat controller. Renewal is accepted only for the same owner while the
lease is still live; it cannot resurrect an expired claim. The caller must
persist each renewal with CAS and reload/reconcile conflicts rather than blindly
retrying. This primitive is not itself a background heartbeat scheduler.

Tests cover success, bounded transient retry, quota blocking, missing
reconnaissance and secret-safe exception handling.
