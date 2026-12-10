# JavaScript durable task ledger parity

**Status:** JavaScript task-ledger and compare-and-swap parity slice merged in PR #386; concurrency and recovery CI passes. A separate, unmerged branch now connects the Worker clock to a read-only shadow observer. No Cloudflare Workflow or production dispatcher is connected.

## State ownership

- The Python-compatible task ledger remains authoritative at the GitHub Contents path state/task-ledger.json on branch agent-ledger.
- Its revision is the GitHub blob SHA returned by a fresh read. A write must include that exact SHA.
- The Durable Object clock owns clock-slot identity, duplicate tick suppression and clock leases. It does not own task records, task attempts, claims or task history.
- Cloudflare Workflows are a later orchestration layer. They must use the ledger CAS contract rather than treating Workflow event state as the authoritative task ledger.

## Implemented JavaScript surface

clock/coordinator/ledger.js provides:

- Version-1 decode, structural validation and deterministic encoding compatible with the Python dataclass schema.
- Python-compatible role, status, repository, task, work-item and claim validation.
- GitHub Contents API load/save using the existing repository, branch and path.
- Exact expected-blob-SHA writes; HTTP 409 is a CAS conflict, HTTP 422 is not reclassified as a conflict.
- Bounded mutation retries. A conflict causes a fresh load and re-execution of the pure mutation against the latest snapshot.
- Lost-response reconciliation: after an ambiguous transport failure, read the current ledger and accept only an exact snapshot match. The client never blindly repeats a possibly committed write.
- Claim, checkpoint, heartbeat renewal, settlement and expired-claim recovery.
- Same-repository active path locks and stale-owner rejection.
- Deep-frozen decoded/loaded snapshots so callbacks cannot mutate the source-of-truth task manifest in memory.
- Exact reconnaissance binding helpers: the report scan ID and reported HEAD must match the task's stored evidence, and the actual checkout HEAD must be rechecked immediately before patch application.
- Rate-limit classification separated from permission failures. Diagnostics do not persist response bodies or credentials.

The serializer uses sorted compact JSON and Python-compatible ASCII escaping. UTC claim timestamps use an ISO offset (+00:00) accepted by the Python parser.

## Test coverage

clock/coordinator/ledger.test.js exercises:

1. Python version-1 schema round-trip and deterministic serialization.
2. Malformed schema, duplicate task IDs, invalid roles and missing reconnaissance evidence.
3. Claim, checkpoint, lease renewal and completion.
4. Active path-lock conflicts.
5. Expired lease recovery and bounded attempt accounting.
6. Rejection of stale owners after a new worker reclaims a task.
7. Heartbeat rejection at exact lease expiry and rejection of naive timestamps.
8. Concurrent independent mutations with a forced CAS race; both updates survive.
9. Simultaneous claims; exactly one owner wins.
10. Concurrent expired-claim recovery; the attempt increments once.
11. Bounded CAS re-read/reapply behavior.
12. GitHub Contents request shape, fixed destination and expected blob SHA.
13. HTTP conflict, validation, rate-limit and permission classification.
14. Lost PUT response reconciliation and ambiguous outcome handling.
15. Credential and response-body non-disclosure.
16. Stale reconnaissance scan, parallel-branch HEAD drift and checkout-base mismatch rejection.
17. Deep immutability of loaded snapshots and rejection of in-place mutation by a callback.

The sandbox scheduler failure transition was also changed to return detached nested task data. Its tests now freeze caller-owned state and verify that a failure transition cannot mutate or share those arrays.

Local validation on Node.js 22: coordinator tests passed. A representative Unicode-bearing task snapshot also matched Python json.dumps(sort_keys=True, separators=(",", ":")) output byte-for-byte.

## Safety boundaries and deferred work

- No live GitHub ledger write was performed by these tests; API behavior is mocked.
- No task was claimed, retried, dispatched or settled in the operational ledger.
- No Cloudflare Worker or Durable Object was deployed or activated. The Worker integration is source-only on `clock-worker-ledger-shadow`.
- No Cloudflare Workflow was created or started.
- No production dispatch, Worker deployment, scheduled execution, paid compute or model inference was enabled. The Worker shadow branch does not claim tasks or write to the central ledger.
- The deferred scheduled run was not edited or triggered.
- The JavaScript ledger is imported by `clock/worker.js` only on `clock-worker-ledger-shadow`, where shadow mode can perform a read-only ledger observation. The adapter's `readOnly` flag rejects `save()` before any network request. This integration is not merged or deployed.
- Updating this PR triggered the existing review-only workflow. Its log confirms Cloudflare and Gemini reviewer calls under the configured zero-cost confirmation gates; it submitted review feedback but did not merge or dispatch an engineering task.

## Credential and execution boundaries

- The future clock/Worker receives only a narrowly scoped central-ledger Contents credential. It must not receive publisher, auditor or merge credentials.
- The independent verifier receives its own auditor identity and review permission only; it must not receive the merge credential.
- The publisher/executor identity may create the sandbox proposal but cannot submit the independent review or merge it.
- The final merge gate uses a separate merge identity and must independently verify the exact PR head, required checks and trusted auditor approval.
- These are separate GitHub identities/tokens and secret scopes, not merely different environment-variable names. Workflow parameters and model prompts must never carry credentials.
- The JavaScript scheduler module is stateless: queue and claim state are explicit snapshot inputs/outputs; there are no module-level mutable identity or claims maps.

## Release gate: repository visibility mismatch

The repository API currently reports OpenFooty-Autonomous-Agents, OpenFooty-Agent-Sandbox and OpenFooty-Agent-Actions as public, while repository documentation describes the central ledger and sandbox as private. This is a verified configuration/documentation mismatch, not a claim that private visibility is a technical requirement for sandbox execution. The owner must decide whether to change visibility or correct the documentation before operational ledger writes. This implementation does not change repository visibility or include credentials.
