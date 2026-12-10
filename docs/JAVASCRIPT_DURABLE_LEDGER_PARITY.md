# JavaScript durable task ledger parity

**Status:** JavaScript task-ledger and compare-and-swap parity slice implemented; local concurrency and recovery suite passes. Not connected to the Worker clock, Cloudflare Workflows, or any production dispatcher.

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

The sandbox scheduler failure transition was also changed to return detached nested task data. Its tests now freeze caller-owned state and verify that a failure transition cannot mutate or share those arrays.

Local validation on Node.js 22: **37/37 coordinator tests passed**. A representative Unicode-bearing task snapshot also matched Python json.dumps(sort_keys=True, separators=(",", ":")) output byte-for-byte.

## Safety boundaries and deferred work

- No live GitHub ledger write was performed by these tests; API behavior is mocked.
- No task was claimed, retried, dispatched or settled in the operational ledger.
- No Cloudflare Worker or Durable Object was deployed or activated.
- No Cloudflare Workflow was created or started.
- No production dispatch, scheduled execution, paid compute or model inference was enabled.
- The deferred scheduled run was not edited or triggered.
- The JavaScript ledger is not yet imported by clock/worker.js; integration waits until parity tests and independent review are complete.

## Release gate: repository visibility mismatch

The repository API currently reports OpenFooty-Autonomous-Agents, OpenFooty-Agent-Sandbox and OpenFooty-Agent-Actions as public. The Python ledger adapter and project documentation describe the central task ledger as private, and the sandbox as an isolated/private execution target. Resolve that configuration/documentation mismatch before connecting any token-bearing runtime or making operational ledger writes. This implementation does not change repository visibility or include credentials.
