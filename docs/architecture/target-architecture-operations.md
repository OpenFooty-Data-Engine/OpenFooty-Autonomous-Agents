# Target architecture — part 3 of 3

Part of [the architecture set](README.md). Security boundaries, operator interface, deployment, non-goals, the decision table and the definition of done.

---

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
