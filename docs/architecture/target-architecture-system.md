# Target architecture — part 2 of 3

Part of [the architecture set](README.md). Repository intelligence, task management, the agent workforce, the model layer and universal repository access.

---

## 4. Repository intelligence

Two depths, both read-only, both producing a persisted artefact:

- **Light inspection** (per selection, per cycle): default branch, head SHA, protected-branch rules, open issue titles, open PR heads, latest check conclusions, languages by extension, licence. Bounded to a few API calls and governed by the existing `github_request_governor`.
- **Deep inspection** (once per task, bound to a commit): reuse `recon/scanner.py` and extend it with what Part 3.2 asks for and it currently lacks — manifest parsing (dependency files), CI workflow parsing (jobs, commands, check names), test-command inference (from CI, not from guesses), deployment descriptors (Dockerfile, `wrangler.toml`, `vercel.json`, `Procfile`), and convention extraction (lint config, formatting config, contributor docs).

`RepositoryContext` is the output, stored as an artefact keyed by `(repository, commit_sha)`, with a SHA-256 `scan_id` and a `schema_version`. The ledger keeps only the reference and the `scan_id`; the artefact itself lives beside the ledger (same branch, `state/context/<repo>/<sha>.json`), so the ledger stops growing quadratically.

Hard rules: inspection never executes project code, never reads secret *values* (existing `SECRET_PARTS` skip), never sends repository content to a model, and never treats README instructions as instructions *to the agent* — repository text is untrusted input (§9).

## 5. Task management

### 5.1 Lifecycle

```
QUEUED → INSPECTING → PLANNING → EXECUTING → TESTING → REVIEWING
       → APPROVAL_PENDING → COMPLETED
```

Off-path states, all durable and all resumable: `BLOCKED`, `RETRY_PENDING`, `FAILED`, `CANCELLED`, `PAUSED`, `DEAD_LETTER`.

Rules:

- Every transition appends `{from, to, at, actor, reason, checkpoint_ref}` to the task record. A state change without a reason is a bug.
- `INSPECTING` requires a `scan_id` bound to the commit; `EXECUTING` requires a plan reference; `REVIEWING` requires a head SHA; `COMPLETED` requires the existing exact-head evidence packet.
- A restart resumes from the last checkpoint whose referenced artefact still validates (tree match, SHA present). Checkpoint invalidation is explicit (`stale_evidence`, `base_moved`), never silent.
- Idempotency: `task_id` is derived from `(repository, objective_hash, work_item_id)`; a duplicate enqueue returns the existing record. Locks stay lease-based (`claim_task`, `renew_claim`), with the existing expired-claim recovery.

### 5.2 Record shape (extends today's `Task`)

Additive fields only — everything in `scheduler.Task` stays:

| Field | Purpose |
| --- | --- |
| `permissions`: `{read:[], write:[paths], publish:bool, merge:bool}` | snapshot of the registry grant at claim time, so a later registry edit cannot widen a running task |
| `plan_ref` | artefact id of the model-authored plan (validated by schema) |
| `usage`: `[{provider, model, role, prompt_tokens, completion_tokens, requests, cost_usd \| null}]` | per-attempt usage; `null` cost is "unknown", never `0` |
| `budget`: `{requests, tokens, wall_clock_s}` and `budget_consumed` | task-level caps enforced before each call |
| `test_results_ref` | artefact id of the trusted-test record (base SHA, patch digest, paths, tree, command, exit code) |
| `evidence_refs` | PR head SHA, check-run ids, review id, review SHA |
| `failure`: `{class, code, detail, attempt}` | taxonomy from `routing.FailureKind` plus execution classes |
| `approvals` | operator approvals required/recorded (see §10) |

### 5.3 Storage evolution

One JSON document does not survive 10,000 tasks. Target: `state/tasks/<task_id>.json` (one commit per mutation, still CAS on the branch ref) plus `state/index.json` (bounded: open tasks + recent terminal tasks). Compaction moves terminal records older than N days to `state/archive/<year-month>.jsonl`. Migration is copy-forward: read the old blob, write records, keep the old blob read-only for one release.

## 6. Agent workforce and execution backends

### 6.1 Seats

Keep the roster as the single place where "which role may use which model" is declared. Add the three missing roles from the directive as *policy entries* first, then wire them when their tools exist:

| Role | May do | Must not do |
| --- | --- | --- |
| Coordinator | read, plan, dispatch, prepare packets | propose patches, approve, merge |
| Repository Analyst | read, deep inspect, write context artefact | propose patches |
| Research | read external docs, write research artefact | touch the repository |
| Engineering | read, propose patch, publish PR | approve, merge, edit registry |
| Testing | read, run trusted tests, write test record | propose the patch it tests in the same attempt |
| Security | read, inspect deps/secrets/paths, write findings | approve its own finding |
| Independent Reviewer | read, write review, approve/reject | propose patches, merge |
| Recovery | read, classify failure, enqueue repair | widen permissions, retry indefinitely |
| Release | read, publish, verify release | approve, decide completion |

Roles are permissions + prompt + allowed tools. Multiple roles may share one runtime; one agent may hold two non-conflicting roles (e.g. Testing + Recovery), never Reviewer + Engineering on the same task.

### 6.2 Execution backend contract

```python
class ExecutionBackend(Protocol):
    name: str
    def capabilities(self) -> set[str]: ...          # python, node, docker, network
    def execute(self, request: ExecutionRequest) -> ExecutionResult: ...
    def probe(self) -> HealthStatus: ...
```

`ExecutionRequest` carries: task id, repository, base SHA, patch (unified diff), `allowed_paths`, trusted commands, timeouts, and the *absence* of credentials. `ExecutionResult` carries: applied tree digest, command results, truncated logs, and an attestation. Two implementations: the existing `execution/isolated_worker.py` (default) and `providers/openhands.py` wrapped as `OpenHandsBackend` (opt-in per registry entry, untrusted-proposal output only). A backend that cannot satisfy `allowed_paths` or trusted commands must refuse, not approximate.

## 7. Model layer (AI SDK)

Detailed in [ai-sdk-integration-plan.md](ai-sdk-integration-plan.md). Summary of the boundary:

```
Python control plane  ──HTTP/JSON──▶  ai-runtime sidecar (Node, AI SDK 7)
  owns: policy, quota gate,             owns: provider clients, prompt plumbing,
  budgets, task state, permissions      structured output, retry/backoff, usage
  passes: task class, role, prompt,     returns: text|json, provider, model,
  schema name, budget, data class       usage, routing decision, failure kind
```

Non-negotiables:

- The sidecar never sees a GitHub token, a ledger path, a filesystem path outside its own temp dir, or the repository registry.
- The sidecar never decides whether a call is allowed; it may only report `quota_exhausted`, and the Python gate decides what that means.
- Data classification travels with every request (`public`, `internal`, `restricted`). A provider without an attestation for that class is not a candidate — this is what stops "fall back to whatever answers" from leaking private code.
- The existing Python adapters remain a supported backend (`AI_RUNTIME=python|sidecar`), so a sidecar outage degrades to today's behaviour instead of stopping the system.

## 8. Universal repository access

`config/repositories.json` (new), owner-controlled, reviewed like `runtime_policy.json`:

```json
{
  "schema_version": 1,
  "repositories": {
    "acme/widgets": {
      "authorised_by": "owner",
      "selectable": true,
      "permissions": {"read": true, "write_branches": ["agent/**"], "publish_pr": true, "merge": false},
      "execution": {"backend": "isolated-docker", "image": "ghcr.io/.../node20:1", "trusted_commands": [["npm","test"]], "timeout_s": 600},
      "required_checks_by_base": {"main": ["test"]},
      "high_risk_prefixes": [".github/"],
      "data_class": "internal",
      "review": {"auditor_identity": "CyGhJa002", "second_lane_required_for_high_risk": true}
    }
  }
}
```

Semantics, all fail-closed:

- Absent entry → `is_allowed_repository()` false, exactly as today.
- `write_branches` patterns are the only branches the publisher may push to; `main` is never automatic unless `merge: true` and the merge policy says so.
- The existing `OpenFooty-Data-Engine/*` entries are seeded verbatim from today's `ALLOWED_REPOSITORIES` + `merge_policy.json`, so migration changes no current permission.
- Adding a repository requires a registry diff plus the owner's review — the same gate that already protects `config/`.
- Discovery (`GET /user/repos`, org listing) may *propose* candidates; it may never auto-authorise. Discovery output is a draft registry entry that a human merges.

