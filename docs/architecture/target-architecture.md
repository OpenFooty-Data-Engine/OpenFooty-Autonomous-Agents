# Target architecture

**Status:** Phase 2 deliverable (design; nothing here is implemented yet).
**Basis:** [current-state-audit.md](current-state-audit.md), audited at `3c8e3c46fb06`.

This is a target *shape*, not a rewrite. Every box below names the existing module that already carries that responsibility, or the smallest new module that would carry it. The rule for the whole design: **the controller owns policy and state; execution backends and model providers are replaceable implementations behind narrow contracts.**

---

## 1. Principles, restated as design constraints

| Principle | Design consequence |
| --- | --- |
| Independent of every project it works on | No repository name, language, owner or domain may appear in control-plane code. All of it is data: repository registry, runtime policy, execution image, test commands. |
| Works on arbitrary authorised repositories | Authorisation is a registry entry with an explicit permission set. Absence from the registry is denial. |
| Repository intelligence is discovered dynamically | Inspection produces a `RepositoryContext` artefact; no profile is assumed and no profile is required for read-only work. |
| AI SDK is infrastructure, not the controller | The model layer is a service behind an HTTP contract. It receives a task description and a budget, returns text/JSON/usage. It never reads the ledger, never holds a repository credential, never decides permissions. |
| OpenHands is an execution environment | Same treatment: a backend behind an execution contract, selectable per task, with its output treated as an untrusted proposal. |
| Existing functionality preserved | New components are additive and behind flags; the current Python path remains the default until parity tests pass. |
| No unnecessary rewrites | Extend `production_cycle`, `ledger`, `completion`, `autonomous_auditor`; do not replace them. |
| Free/high-quota inference first | The zero-cost gate stays the single authority (existing `ZERO_COST_CONFIRMATION_ENV` + allowlists), and the new layer must *call* it, not reimplement it. |
| Provider failure must not destroy progress | Checkpoints are written before every model call; a failed call is a classified, resumable event, not an exception that unwinds the cycle. |
| Security independent of AI decisions | Permissions are evaluated in Python against the registry and role contract. Model output is data. |
| Verifiable completion | Completion stays exact-head and evidence-gated; nothing in the new layer can mark a task complete. |
| Human approval available | An approval queue exists in state, even if its first UI is an issue comment. |
| Maintainable, extensible, recoverable | One scheduler, one ledger, one evidence reader, one provider registry. |

## 2. Component map

```
                          ┌──────────────────────────────────────────┐
                          │  Control plane (Python, existing)        │
                          │  coordinator/production_cycle.py         │
                          │  • startup/health      • inventory       │
                          │  • selection           • priorities      │
                          │  • assignment          • scheduling      │
                          │  • permissions         • recovery        │
                          │  • reporting           • completion      │
                          └───────┬───────────────┬──────────────────┘
                                  │               │
              ┌───────────────────▼──┐      ┌─────▼────────────────────┐
              │ Repository registry  │      │ Task store (ledger)      │
              │ + inspection         │      │ per-task records + index │
              │ (new, thin)          │      │ (evolve existing)        │
              └──────────────────────┘      └──────────────────────────┘
                                  │
   ┌──────────────────────────────┼─────────────────────────────────────┐
   │                              │                                     │
┌──▼───────────────┐   ┌──────────▼───────────┐   ┌───────────────────▼────┐
│ Model layer      │   │ Execution backends   │   │ Delivery + review      │
│ (new: ai-runtime │   │ (existing, pluggable)│   │ (existing)             │
│  sidecar, TS)    │   │ • isolated Docker    │   │ • github_pr_publisher  │
│ • providers      │   │ • OpenHands adapter  │   │ • autonomous_auditor   │
│ • router         │   │   (wire, don't write)│   │ • completion/merge gate│
│ • fallback       │   │ • future: any        │   │ • merge runtime        │
│ • schemas        │   │                      │   │                        │
│ • usage          │   │                      │   │                        │
└──────────────────┘   └──────────────────────┘   └────────────────────────┘
```

Everything left of the vertical divider is *replaceable*. Everything right is *authoritative*.

## 3. Autonomous control plane

Keep `coordinator/production_cycle.py` as the entrypoint. Split its responsibilities by extraction, not by a new service:

| Responsibility | Today | Target |
| --- | --- | --- |
| Startup/health | `activation.py`, `monitor.py` | unchanged |
| Repository inventory | static `runtime_policy.execution_targets` | registry (`config/repositories.json`) + optional discovery |
| Selection (Mode B) | none | `selection.py`: score authorised repos by open issues, failing CI, stale PRs, declared backlog |
| Task creation/priorities | `intake.py`, `issue_intake.py`, `scheduler.py` | unchanged + explicit `BLOCKED`/`RETRY_PENDING` transitions |
| Assignment | `role_routing.py` + roster | unchanged; add capability→role table |
| Scheduling | `runtime.py`, `worker.py` | unchanged; bounded parallelism per `.agents_tmp/PLAN.md` Phase 2 |
| Permissions | `role_contract.py`, `access_policy.py`, runtime policy | registry-backed, same fail-closed helpers |
| Execution coordination | `executor.py` | execution-backend interface (§6) |
| Progress monitoring | `monitor.py` | alert identity, dedupe, escalation |
| Failure recovery | `repair_planner.py`, ledger leases | + failure taxonomy persisted per attempt + dead letter |
| Completion verification | `completion.py`, `merge_gate.py` | one evidence reader |
| Operator reporting | issues, run logs | reporting contract (§10) |

### 3.1 Mode A and Mode B

- **Mode A (assigned):** operator supplies `{repository, objective, permissions, priority?, deadline?}`. Intake validates the repository against the registry, records the requested permission set in the task, and refuses to queue anything the registry does not allow.
- **Mode B (self-selected):** the controller enumerates registry entries the operator marked `selectable`, runs `inspect()` (cheap: branch state, open issues, check status, last task history), scores candidates, and records *why* it chose one:

```json
{"task_id":"auto-2026-12-27-001","repository":"acme/widgets",
 "selection":{"score":0.71,"signals":{"failing_checks":2,"open_issues":14,
 "stale_pr_days":9,"last_tasked_days":21},"rejected":["other/repo: quota exhausted"]}}
```

The score must be explainable in one line per signal. No selection may depend on repository subject matter — only on measurable state and declared permissions.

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

## 9. Security boundaries

| Boundary | Rule |
| --- | --- |
| Model → permissions | Model output is data. No path, command, or credential set may come from model text; `allowed_paths` and commands come from the registry. |
| Model → secrets | Secrets never enter a prompt, a log, an artefact, or a sidecar request. Existing `SECRET_PATTERNS` scanning stays in the audit path. |
| Repository content → instructions | README, issues, PR bodies, code comments and fetched docs are untrusted. They are quoted as data, never concatenated into an instruction channel; `instructions` (the v7 name) is set only by server-side code. |
| Reviewer → implementer | Distinct identity, distinct lane, no shared context. Enforcement is `role_contract`, not prompt text. |
| Publisher → merger | Distinct tokens; merge requires the gate's evidence and a human or explicitly authorised policy. |
| Task → task | Permissions are snapshotted at claim time; a registry edit cannot widen a running task. |
| Operator → system | Consequential actions (write outside allowlist, merge to `main`, delete, deploy) require a recorded approval. |

## 10. Operator interface and reporting

Minimum viable, no new hosting: a reporting contract emitted by every cycle —

```json
{"cycle":"2026-12-27T09:00Z","repository":"acme/widgets","task":"auto-…-001",
 "role":"engineering","model":"gemini-3.8-flash","state":"TESTING",
 "completed":["plan","patch","isolated tests"],"blocked":null,
 "needs_approval":false,"links":{"pr":"…","run":"…","evidence":"…"}}
```

First surface: one rolling GitHub issue per repository ("Agent status — acme/widgets") updated in place, replacing one-issue-per-event. Second surface (later, separate decision): a static read-only page generated from the same JSON, reachable from a phone.

## 11. Deployment topology

Keep GitHub Actions as the orchestrator (no new paid service), with `clock/` (Cloudflare Worker) as the durable, non-Actions cousin that already implements ledger/scheduler parity:

- Coordinator: existing `coordinator-cycle.yml` (2 workers, 30-minute schedule) unchanged in shape.
- Model layer: same job, sidecar started as a local process (`node packages/ai-runtime/dist/server.js --port 0`), health-checked before the cycle, killed after.
- Execution: existing Docker isolation; per-repository images declared in the registry.
- State: `agent-ledger` branch (existing), per-task records after migration.
- Recovery: leases + checkpoint validation + one retry class per failure; no unbounded restart loops.

## 12. Non-goals

- No microservice split, no queue service, no new database, no new paid infrastructure.
- No rewrite of the completion/merge gates, auditor, publisher or ledger semantics.
- No autonomous merge to branches the registry does not name.
- No model-authored permissions, ever.
- No "AI SDK migration" that removes the Python adapters before parity is demonstrated.

## 13. Decisions that require operator approval

| # | Decision | Options | Recommendation |
| --- | --- | --- | --- |
| D1 | Where the AI SDK layer runs | (a) local Node sidecar inside the coordinator job; (b) separate deployed service; (c) skip AI SDK, keep Python adapters | (a) — no new hosting, degrades to (c) |
| D2 | Package layout | (a) `packages/ai-runtime/` + npm workspaces; (b) keep Python-only | (a), additive |
| D3 | Node version in CI | (a) stay on 22; (b) move to 24 LTS | (b) — AI SDK 7 requires ≥22 and 22 is out of maintenance |
| D4 | Repository registry scope | (a) OpenFooty only, structure ready; (b) add unrelated repos now | (a) now, (b) after §8 lands and one dry-run repo passes |
| D5 | Ledger evolution | (a) per-task records + index; (b) keep single blob and extend | (a) before adding seats |
| D6 | Alert surface | (a) rolling per-repo status issue; (b) keep per-event issues | (a) |
| D7 | Budget | keep `maximum_spend: 0` and free-tier only | keep |
| D8 | Merge authority for new repositories | (a) human merge always; (b) automated when policy allows | (a) for anything outside OpenFooty |
| D9 | Football completion seat | (a) keep scheduled here; (b) move to a project profile | (b), later, to satisfy domain independence |

## 14. What "done" looks like

- Two unrelated repositories (different languages) inspected and worked without code changes to the control plane.
- Mode B selects a repository and prints one line per signal explaining why.
- Provider failure mid-task leaves the task resumable, with usage and failure class recorded.
- Malformed model output is rejected by schema, never parsed leniently into a patch.
- A deliberately defective change is rejected by the reviewer, and the rejection is bound to the head SHA.
- Unauthorised writes are refused with a reason the operator can read.
- An interrupted cycle resumes from its checkpoint after a restart.
- Cost report says `0` only where it is known to be `0`.
