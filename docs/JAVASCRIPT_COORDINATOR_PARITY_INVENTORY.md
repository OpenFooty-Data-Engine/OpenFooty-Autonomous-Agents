# JavaScript coordinator parity inventory

**Scope:** sandbox-only execution for `OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox`.
**Status:** Stage A inventory complete; Stage B has a first pure-JavaScript policy/evidence slice. No model calls, GitHub writes, deployment, credentials, or production dispatch are included in this prototype.

## Source-of-truth boundaries

- `config/runtime_policy.json` is owner-maintained policy. It currently contains exactly one execution repository: the sandbox, with required check `sandbox-tests`, trusted test command `python -m unittest discover -s tests -v`, and a 300-second command timeout.
- `openfooty_agents/contracts/role_contract.py` defines the broader repository universe and roles. The control-plane repository is review-only; it is not an execution target.
- `openfooty_agents/policies/access_policy.py` defines the sandbox path profile. The only allowed sandbox code-change path is `tests/test_agent_sandbox.py`.
- The central task ledger is stored through GitHub Contents with blob-SHA compare-and-swap. It is not interchangeable with the Durable Object clock state.
- The Durable Object clock owns UTC slot identity, duplicate suppression, and tick leases. It does not own task state or task attempt history.

## Responsibility-by-responsibility parity map

| Responsibility | Current Python implementation | Required JavaScript/Worker equivalent | Parity evidence required |
|---|---|---|---|
| Runtime configuration | `production_cycle.load_runtime_policy`, `require_sandbox_only_policy` | Strict JSON schema validator with exactly one repository key | Reject missing/unknown keys, empty identities, extra repositories, malformed checks/commands, invalid timeout and owner-signoff settings |
| Role/action policy | `contracts/role_contract.py` | Immutable server-owned action table; never model-selected | Auditor cannot dispatch or publish; engineering cannot approve or merge; repository remains sandbox-only |
| Task schema and scheduling | `coordinator/scheduler.py` | Pure deterministic task validator and selector | Preserve status transitions, priority ordering, dependency checks, path conflicts, retry budget and task splitting |
| Durable task ledger | `coordinator/ledger.py`, `integrations/github_ledger.py` | GitHub Contents adapter with blob-SHA CAS; Workflow state only stores orchestration cursor | Concurrent writers, 409 conflict, retry budget, schema validation, lost response, stale version, and idempotent re-read |
| Claims and leases | `claim_task`, `renew_claim`, `finish_task`, `LeaseHeartbeatExecutor` | Workflow-owned claim/lease protocol coordinated with ledger CAS | Duplicate tick, duplicate Workflow ID, expired lease, renewal race, stale owner settlement, process restart |
| Recovery | `recover_expired_claims`, `apply_failure` | Durable retry classifier and explicit retry scheduling | Cooldown does not consume task attempt; transient bounded retry; quota/configuration blocks; expired claims recover exactly once |
| Repository reconnaissance | `runtime.scan_next_ready_task_once`, `recon.scanner`, `production_cycle._git_checkout` | Read-only GitHub API reads at an immutable base SHA; no project code execution in Worker | Clean base, scan ID digest, base SHA binding, source-size limits, no mutable-branch TOCTOU |
| Model routing | `providers/role_routing.py`, `gemini_model_router.py`, `http_adapters.py`, `live_api.py` | Provider adapter behind server-owned allowlist and quota ledger | Only explicitly allowed zero-cost models; project confirmation; bounded retries; provider-specific cooldowns; no paid fallback |
| Gemini Live | `providers/live_api.py` | Optional Live tool-call adapter with fixed Worker tool names | Handle function-call lifecycle and errors; no arbitrary URLs, shell, secrets, or model-selected repository/path; no assumption of code execution |
| Patch generation | `providers/code_patch_agent.py`, `providers/code_patch.py` | Structured text-model proposal adapter | Exact JSON schema; size/path limits; reject deletion, rename, symlink, binary, duplicate headers and unapproved path |
| Patch preparation | `execution/sandbox.py` | **Not ported**; avoid applying untrusted patch in Worker | If retained, a trusted isolated runner must reproduce patch digest, base SHA, changed paths and result tree SHA |
| Test execution | `execution/isolated_worker.py`, `execution/sandbox.py` | Sandbox public PR CI as test runner, after hardening | No secrets; minimal permissions; immutable action pins; trusted workflow; exact PR head and base; required checks all successful |
| PR publication | `integrations/github_pr_publisher.py` | Least-privilege publisher adapter, isolated from model | Verify publisher identity; exact base SHA; deterministic branch; idempotent duplicate handling; verify resulting commit/tree; no merge permission |
| Independent review | `coordinator/autonomous_auditor.py` | Existing independent reviewer remains a separate actor | Reviewer identity from trusted policy; approval tied to current head SHA; model publisher cannot review own PR |
| Completion evidence | `integrations/github_completion.py`, `coordinator/review.py` | Read-only evidence adapter | Paginated checks/reviews; current PR head and base; exact reviewer SHA; exact tested tree; stale evidence rejected |
| Merge gate | `coordinator/github_merge_runtime.py`, `coordinator/merge_gate.py` | Separate guarded merge authority; excluded from first Worker prototype | Distinct identity; all required evidence; protected branch policy; expected-head SHA; no model or publisher merge capability |
| GitHub API governor | `coordinator/github_request_governor.py` | Per-identity request budget/cooldown state in Durable Object or a dedicated CAS document | Primary/secondary identity isolation; request reserves; Retry-After; cache invalidation after mutation; quota deferral without consuming task attempts |
| Settlement and audit | `production_cycle.py`, `coordinator/ledger.py` | Workflow terminal handler and CAS ledger update | Persist safe diagnostics only; no token/provider exception body; terminal state idempotent; restart/replay cannot duplicate PR or merge |

## Important implementation decisions

### Keep the first migration deliberately smaller

The initial JavaScript prototype should not attempt to port the Docker worker or merge gate. It should establish a pure, testable security core first:

1. Exact sandbox-only runtime policy.
2. Exact sandbox repository and approved path.
3. Strict patch-envelope metadata (without applying the patch).
4. Exact current PR head/base and trusted required-check evidence.
5. Configured independent reviewer identity bound to the current head.

The model output is always untrusted. Repository, path, test command, publisher identity, reviewer identity, merge policy, and API destination are selected by trusted code/configuration only.

### Do not treat CI green as the old Docker attestation

The existing Docker path prepares the patch on a trusted host, runs a read-only checkout in a network-disabled disposable container, then verifies base SHA, patch digest, changed paths and resulting tree. A GitHub check conclusion alone does not prove all of those properties.

For the first API-driven approach, the Worker must independently inspect the PR's complete changed-file set and Git tree at the exact head. The sandbox CI must run trusted tests on that same head with no secrets. If the CI workflow itself can be modified by a patch, a patch that touches workflow policy must be rejected before publication; the current sandbox path allowlist already restricts changes to one test file.

### Live model is optional, not a control-plane dependency

The existing `live_api.py` uses a Live session in text-only mode and collects text chunks. It does not process function-call requests. The first JavaScript coordinator should use the current text-model adapter for strict patch JSON. A later Live adapter may call a fixed set of Worker tools, but durable Workflow state—not the Live session—must own task progress and retries.

## Stage B prototype delivered in this branch

Files:
- `clock/coordinator/policy.js`
- `clock/coordinator/policy.test.js`
- `clock/coordinator/scheduler.js`
- `clock/coordinator/scheduler.test.js`

Implemented pure functions:
- `assertSandboxOnlyPolicy`: rejects additional repositories, malformed trusted identity lists, unknown policy keys, invalid commands/checks/timeouts and malformed owner-signoff policy.
- `assertSandboxTarget`: accepts only the exact sandbox repository and `tests/test_agent_sandbox.py`.
- `validateSandboxPatchEnvelope`: checks base SHA, patch digest, result-tree SHA and exact path metadata. It does **not** apply or execute the patch.
- `assertExactHeadEvidence`: requires test and review evidence to match the current PR head and base, all configured required checks to succeed, and the reviewer to be in the trusted auditor allowlist.

The contract tests are wired into the control-plane repository's existing test workflow using `node --test clock/coordinator/policy.test.js` and `node --test clock/coordinator/scheduler.test.js`. The scheduler slice ports deterministic priority/dependency/path-conflict selection and bounded failure transitions: cooldowns defer without consuming attempts; transient/invalid output consumes bounded attempts; quota/configuration/permission/unknown failures block; refusals terminate. They do not dispatch work or access credentials.

## Acceptance gates before any production integration

- [ ] Policy parity against Python tests, including malformed JSON and expanded repository set.
- [ ] Task/ledger serialization fixtures generated from the current Python implementation.
- [ ] CAS adapter tests for concurrent updates and 409 conflicts.
- [ ] Deterministic task scheduling and retry parity tests.
- [ ] Quota governor parity tests, including both publisher identities and protected reserves.
- [ ] Model output schema and path-validation adversarial tests.
- [ ] No patch application or project-code execution in Worker.
- [ ] Sandbox CI workflow reviewed and immutable action references pinned.
- [ ] Exact-head PR check and independent review evidence tested against real read-only fixtures.
- [ ] Publisher credentials restricted to PR creation; merger credentials isolated.
- [ ] Workflow step budget measured under realistic retries and long review waits.
- [ ] Shadow-mode parity against Python results before any cutover.
- [ ] Explicit owner approval before deployment or dispatch activation.

## Current stage result

Stage A is complete as a source-based inventory. Stage B has only the first pure policy/evidence primitives and tests. The implementation is intentionally not connected to GitHub, Gemini, the task ledger, a Workflow binding, or the clock. No existing scheduled workflow, deployment, credential, or production dispatch flag was changed.

## Independent-review evidence quality finding

The review process must distinguish repository file content from pull-request conversation metadata (title, body, injected UI footers, comments, and external tracking links). A review finding is actionable only when its repository path exists in the changed-file manifest and its cited line/range is verified against the exact head diff or file blob. A conversation footer must never be treated as source code or a source-file line.

The JavaScript evidence primitive now requires:
- CI evidence to identify the same exact head SHA as the current open PR;
- tested base SHA to remain unchanged;
- every configured required check to conclude `success`;
- reviewer identity to belong to the configured independent auditor allowlist;
- review state to be `APPROVED`; and
- review commit SHA to equal the current PR head.

This is still a contract primitive. The future GitHub evidence adapter must fetch paginated checks and reviews and populate these fields from GitHub's structured API responses, not from PR body text or model interpretation.
