# Target architecture

**Status:** Phase 2 deliverable (design; nothing here is implemented yet).
**Basis:** [current-state-audit.md](current-state-audit.md), audited at `3c8e3c46fb06`.

This is a target *shape*, not a rewrite. Every box below names the existing module that already carries that responsibility, or the smallest new module that would carry it. The rule for the whole design: **the controller owns policy and state; execution backends and model providers are replaceable implementations behind narrow contracts.**

---

The document continues in parts 2-3; see [README.md](README.md).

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

