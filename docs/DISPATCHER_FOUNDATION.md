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
Cloudflare Workers AI, NVIDIA, ModelScope, OpenRouter, Runcrate, the AI SDK
Gateway, or Z.ai. Provider-specific HTTP adapters,
credential/endpoint validation, quota-aware selection and a production workflow
that supplies the executor remain required before autonomous model execution
can be enabled.

The worker must run in the central private repository with a stable lane-specific
concurrency group and `cancel-in-progress: false`. Engineering 1 and Engineering 2
use separate groups so their independent tasks can execute concurrently, while
runs within each lane remain serialized. The shared GitHub-backed ledger is
protected by compare-and-swap writes, task leases, and path locks; a worker must
reselect after conflicts and may never steal an active claim. A worker run should
use a lease longer than the provider request timeout. Long-running execution is
wrapped by a CAS-backed lease heartbeat. The worker renews only the same owner's
still-live claim, reloads before each write, and persists against the exact blob
SHA. Heartbeat failures, conflicts, ownership loss and lease expiry prevent
settlement. The heartbeat thread is stopped and joined before final settlement.

Tests cover success, bounded transient retry, quota blocking, missing
reconnaissance and secret-safe exception handling.


## Mandatory completion evidence gate

A successful executor boolean is not sufficient to settle a task. The worker
now requires a `CompletionEvidence` packet validated by
`openfooty_agents.coordinator.completion`. It must bind the PR to the approved
repository and exact head SHA, prove the published Git tree equals the tested
tree, show every required check completed successfully on that exact head,
and include an approval from an independent auditor reviewing the same SHA.
Draft PRs, stale checks/reviews, missing evidence and required-but-missing owner
sign-off are rejected. Invalid success claims become bounded invalid-output
failures and are requeued or failed according to the task retry budget.

This gate verifies supplied evidence; a production monitor must retrieve the
PR, commit tree, check runs and review from GitHub itself. Never trust model
narrative or a manually typed "tests passed" claim as evidence.


The integrated runtime combines CAS lease-heartbeat renewal and the exact-PR completion evidence gate in the same dispatcher lifecycle. The heartbeat is stopped and joined before the completion evidence is evaluated and before the ledger is settled.


## Staged PR review checkpoint

Publishing a PR and receiving its required checks/review are separate lifecycle
stages. An executor may return a validated review checkpoint after the publisher
creates a PR. The worker releases its lease and persists the task as
awaiting_review, including only the repository, PR number, tested base/tree
SHAs, required check names, and trusted auditor/owner login allowlists. It does
not retry patch generation or create a duplicate PR while waiting.

A separate serialized review reconciler reloads the current PR, commit tree,
required check runs and independent review through the read-only GitHub evidence
reader. Missing checks, missing approval, and transient read failures leave the
task awaiting review. Only complete evidence for the exact current PR head
settles the task as completed. Invalid checkpoints are blocked for operator
repair. The reconciler uses one compare-and-swap write and never blindly retries
a conflict.


## Bounded coordinator runtime cycle

`openfooty_agents.coordinator.runtime.run_cycle` now provides the deterministic
ordering for one coordinator tick:

1. Reconcile saved PR-review checkpoints first.
2. Keep incomplete or temporarily unreadable reviews pending.
3. Dispatch at most one newly ready, previously scanned task.
4. Stop on ledger CAS/storage conflicts; do not retry stale writes.

This is tested with an in-memory ledger and fake evidence/executor boundaries.
It is not a hosted scheduler, does not create tasks, and does not provision
isolated workers. Production callers may run one worker per lane concurrently
using distinct lane-specific concurrency groups. All shared-ledger mutations
must retain bounded CAS retries, lease ownership checks, and path-lock
reselection; evidence, provider, sandbox and publisher components remain
separately permissioned.


## Commit-bound reconnaissance before dispatch

The bounded runtime cycle now invokes the read-only scanner for the
highest-priority ready task before dispatch. The report must identify the
exact GitHub repository, contain a complete inventory, prove a clean working
tree and safe scan policy, and include the current Git HEAD. The coordinator
recomputes the report digest and persists both its SHA-256 scan ID and the
40-character base commit SHA. It refreshes this evidence before every dispatch.

The sandbox executor requires that exact base SHA as `expected_base_sha` and
refuses to apply a patch if the checkout has moved since reconnaissance. The
publisher separately verifies the tested base against the target branch before
creating a PR. A report mismatch, dirty checkout, incomplete scan, digest
mismatch, or CAS conflict stops the cycle before the task is claimed.


## Validated task intake

`openfooty_agents.coordinator.intake.enqueue_task` is the ledger intake
boundary. It accepts only fresh queued tasks, enforces the target repository's
path-access profile, rejects secret/generated/data paths and stale scan state,
and splits bulk work only at independent `WorkItem` boundaries (two items per
task by default, with a hard maximum of five). It writes the resulting task set
with one CAS operation. Identical repeated submissions are idempotent; ID
conflicts, partial chunk duplicates, and CAS conflicts fail closed.

Intake does not claim tasks or run agents. The coordinator cycle subsequently
performs fresh repository reconnaissance, pins the task to the exact commit,
and only then claims work.
