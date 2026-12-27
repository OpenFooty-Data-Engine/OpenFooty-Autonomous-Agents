# Migration and implementation checklist

**Status:** Phase 0 (0.2 provider rename), Phase 1 items 1.2 (taxonomy) and 1.3 (superseded-run
alerts) and Phase 2 (repository registry) are implemented; the rest below is still a plan.
**Baseline:** `main@3c8e3c46fb06`; `python3 -m unittest discover -s tests -q` → 1203 tests, OK (73.5 s).

Ordering rule: **reliability before capability.** Every item in Phase 1 is failure bookkeeping that already exists in production; every item in Phases 3–5 adds load to it. Doing it the other way multiplies the failure mode the ledger already shows (106 of 150 failures are evidence/ancestry bookkeeping, not coding).

Each item lists *definition of done* and the command or artefact that proves it. An item is only "done" when the proof exists in the same PR.

---

## Phase 0 — Decisions (blocks everything downstream)

| # | Item | DoD | Proof |
| --- | --- | --- | --- |
| 0.1 | Approve D1–D9 from [target-architecture-operations.md](target-architecture-operations.md) §13 | written decision in the PR that starts Phase 1 | PR description |
| 0.2 | Decide the `ai_sdk` naming collision (existing gateway entry vs new SDK layer) | one name per concept; `config/provider_manifest.json` and `agent_roster.json` consistent | `grep -r ai_sdk` returns only the renamed entry or the new package |
| 0.3 | Confirm `$0` policy is retained for everything in scope | `config/agent_roster.json.cost_policy.maximum_spend == 0` unchanged | diff shows no change |

## Phase 1 — Reliability (no new capability)

### 1.1 Ledger scale

- [ ] **Per-task records + bounded index**, keeping CAS-on-branch and lease semantics.
- [ ] **Archive** terminal records older than N days to `state/archive/<yyyy-mm>.jsonl`.
- [ ] **Migration copy-forward** from `state/task-ledger.json`, old blob kept read-only for one release.

DoD: `state/tasks/<id>.json` per task; `state/index.json` < 200 KB; a mutation touches one record and the ref, not a megabyte; `tests/test_ledger.py` lease/CAS/recovery tests pass unchanged.
Proof: new `tests/test_task_store_migration.py` replays the current 1.05 MB blob into records and asserts identical query results; `state/index.json` size printed.

### 1.2 Failure taxonomy and dead letter

- [x] Persist a `failure_class` on the task record (provider `FailureKind` values plus
      `evidence_stale`, `base_moved`, `pull_request_closed`, `lease_expired`), written where
      the failure is decided. Done in `openfooty_agents/coordinator/failures.py`.
- [ ] Add `DEAD_LETTER` after `max_attempts`; the monitor reads it instead of inferring from text.
- [ ] Fix the dominant classes at source: `evidence_stale` and `base_moved` get explicit repair
      paths, not a generic retry. The class now makes the size of each path measurable
      (`ledger_audit` reports `evidence_unproven` and `base_descent_mismatch`).

DoD: no failure is recorded only as free text; `ledger_audit.classify` reads the persisted class.
Proof: `tests/test_failure_taxonomy.py` with one fixture per class; replay of current ledger shows 100% of 150 failures classified without text heuristics.

### 1.3 Alert lifecycle

- [x] Per-run coordinator alerts close once a later run succeeds (previously every failed
      run left an issue open forever). Task alert bodies now name the failure class.
- [ ] Alert identity = `(repository, task_id, class)`; one issue per generation collapses.
- [ ] Retention window for resolved alerts.
- [ ] Release-watch: one issue updated per repository instead of one per version
      (#725, #733, #762, #769, #822 collapse to one).

DoD: a simulated 100-task outage produces ≤ 5 open issues; recovery closes them.
Proof: `tests/test_alert_identity.py`; manual dry run against a scratch repository.

### 1.4 Evidence readers → one

- [ ] Extract one collector used by `GitHubCompletionEvidenceReader` and `github_merge_runtime.collect_evidence`; keep `github_evidence.py` as the selection authority.
- [ ] Route reads through `github_request_governor` (cache + budget), and skip full reads when `(state, head.sha, updated_at)` is unchanged.

DoD: same head yields identical evidence from both gates; per-pending-PR API calls drop measurably.
Proof: `tests/test_evidence_gate_parity.py` extended to compare both readers over recorded fixtures; governor `snapshot()` before/after in the PR body.

### 1.5 Provider smoke matrix

- [ ] Either make the nightly `provider-smoke-matrix.yml` green, or convert it into a reported health signal that does not fail the run (five consecutive failures make red meaningless).
- [ ] Record which model failed the reviewer-schema probe and why (quota vs schema) in the run summary.

DoD: the workflow's conclusion is meaningful for 7 consecutive runs.
Proof: run URLs.

## Phase 2 — Repository authorisation registry (Part 6) — done

- [x] `config/repositories.json` with the schema in [target-architecture-system.md](target-architecture-system.md) §8, **seeded from today's `ALLOWED_REPOSITORIES`, `ALLOWED_ORGANIZATIONS`, `merge_policy.json` and `runtime_policy.json`** — migration must not change any current permission.
- [x] `role_contract.is_allowed_repository()` reads the registry; absent = denied.
- [x] Permission snapshot recorded on the task at claim time; a later registry edit cannot widen a running task.
- [x] Access audit: a command that prints, for each repository, the effective permissions and the source line that granted them.

DoD: adding a repository is a registry-only diff; removing one revokes access on the next claim.
Proof: `tests/test_repository_registry.py` (grant, revoke, wildcard, absent); `python -m openfooty_agents.policies.access_audit` output attached.

How it works: `config/repositories.json` is an ordered grant list, first match wins, so
`{"pattern": "org/repo", "access": "denied"}` placed above `{"pattern": "org/*"}` revokes the
wildcard for that one repository without a code change. `access` is one of `execute`,
`review_only`, `inspect` (read-only: eligible for inspection, never for execution without a
runtime profile) or `denied`. An unreadable registry denies everything rather than falling back
to the compiled seed, so a broken file cannot silently re-grant a revoked repository.

The seed is parity-tested, not trusted: `tests/test_repository_registry.py` compares the registry
with `ALLOWED_REPOSITORIES`, `REVIEW_ONLY_REPOSITORIES` and `runtime_policy.json.execution_targets`,
so the two cannot drift while the constants remain published for importers.

`TaskClaim.access` carries the decision in force when the lease was taken
(`{repository, access, pattern, registry_version}`), so a registry edit mid-task cannot widen a
running claim; the field is optional, and an older ledger payload without it still decodes.

Nothing was revoked in this change. Today's effective permissions are identical: the same five
repositories are allowed, `OpenFooty-Autonomous-Agents` is still review-only, and any other
`OpenFooty-Data-Engine` repository is still inspectable.

Outstanding for Test I: the refusal path now exists at claim, review and completion, but the
"unauthorised write refused with a readable reason" demonstration needs the write path from Phase
3 to be exercised against a repository that the registry denies.

**Test A (independence)** and **Test I (permissions)** are satisfiable at the end of this phase for read-only inspection; write paths need Phase 3.

## Phase 3 — Repository intelligence and task lifecycle

- [ ] Deep inspection: manifests, CI jobs and check names, test-command inference from CI, deployment descriptors, conventions. Output `RepositoryContext` artefacts keyed by `(repo, sha)`.
- [ ] Lifecycle states `INSPECTING → PLANNING → EXECUTING → TESTING → REVIEWING → APPROVAL_PENDING → COMPLETED` plus `BLOCKED/RETRY_PENDING/CANCELLED/PAUSED/DEAD_LETTER`, each transition with `{from,to,at,actor,reason,checkpoint_ref}`.
- [ ] Planning artefact (schema-validated) before execution; a plan that touches paths outside the grant fails closed.
- [ ] Per-task `budget` and `usage` (tokens, requests, `cost_usd` nullable), enforced before each model call.

DoD: a second, unrelated repository (different language) is inspected and planned with no control-plane code change.
Proof: Test A run on a dry-run repo; plan artefact validated; budget refusal test.

## Phase 4 — AI SDK layer (Part 4)

Full design in [ai-sdk-integration-plan.md](ai-sdk-integration-plan.md). Condensed order:

- [x] Rename `ai_sdk` provider entry to `ai_gateway` (0.2). The id, its `AI_GATEWAY_*` variables and the workflow mappings moved together; `AI_SDK_*` now belongs to `packages/ai-runtime` alone. Operators must rename `AI_SDK_BASE_URL`, `AI_SDK_MODEL`, `AI_SDK_FREE_MODELS` and `AI_SDK_ZERO_COST_CONFIRMED` to their `AI_GATEWAY_*` equivalents.
- [ ] `packages/ai-runtime/` skeleton: server, provider registry, schemas, classification parity, mock-gateway tests, CI job on Node 24.
- [x] `AiRuntimeClient` (stdlib urllib) + `AI_RUNTIME=shadow` wiring at one call site.
  Landed: the client (PR #825) and the shadow runner in `openfooty_agents/providers/ai_runtime_shadow.py`,
  wired into `generate_with_fallback` (the single funnel every model call passes through).
  Proof: `tests/test_ai_runtime_shadow.py` — real loopback endpoint for both routes, one test driving a
  real provider call and asserting the record, one killing the sidecar mid-run and asserting the Python
  answer survives. Rollback exercised in the same file: with `AI_RUNTIME` unset no socket is opened.
  Landed next: `openfooty_agents/providers/ai_runtime_parity.py` reads the JSONL log and prints the
  promotion table (identical/differs/refused/unavailable per provider, identical rate over answered
  calls only) and exits non-zero below `--require-identical-rate` (default 0.9), so promotion is a
  command with an exit code rather than an opinion.
  Still open in Phase 4: measured parity on the real fixtures, a second model lane (Test C) and the
  sidecar as a *primary* route for one task class.
- [ ] Router/breaker + routing log persisted into the task record.
- [ ] Expand seats only on parity evidence; high-risk review last and only with approval.

DoD (per step): parity report shows schema-valid output on the same fixtures; `AI_RUNTIME=python` rollback exercised in the same PR.
Proof: parity test output; a run with the sidecar killed mid-cycle that still completes on the Python path.

**Tests C (routing), D (provider failure), E (quota), F (structured outputs), L (cost)** are satisfiable in this phase — each maps to a named test in the integration plan §7.

## Phase 5 — Execution backends and OpenHands (Part 5)

- [ ] `ExecutionBackend` protocol; wrap existing `isolated_worker.py` as the default backend with no behaviour change.
- [ ] Wrap `providers/openhands.py` as `OpenHandsBackend`; add to execution policy as opt-in per repository.
- [ ] Evaluate MCP as the OpenHands interface; record the decision either way.
- [ ] Enforce: OpenHands output is an untrusted proposal; it cannot publish, approve, merge or write the ledger.

DoD: Test G (full lifecycle on the OpenHands backend for one harmless task) with the same evidence gate as the Docker backend.
Proof: run URL, PR link, ledger record, attestation.

## Phase 6 — Operator visibility (Part 11)

- [ ] Reporting contract emitted every cycle (single JSON line).
- [ ] One rolling status issue per repository, updated in place, linking PR/run/evidence.
- [ ] Approval queue as a state field + issue command (`/approve <task> <action>`), recorded with actor and timestamp.

DoD: an operator can answer "what is it doing, on which repo, with which model, what is blocked, what needs approval" from the issue alone, on a phone.
Proof: screenshot-equivalent markdown; a dry run with one blocked task and one approval request.

## Phase 7 — Final acceptance (Part 12)

Run and record each, with links:

| Test | What must be shown | Phase needed |
| --- | --- | --- |
| A Independence | two unrelated repos, different languages, inspected/worked with no code change | 2–3 |
| B Selection | Mode B picks a repo and prints one line per signal | 3 |
| C Routing | two task classes use two different models, logged | 4 |
| D Provider failure | primary unavailable → fallback, task state intact | 4 |
| E Quota | 429/daily exhaustion → backoff, cooldown, no request multiplication | 4 |
| F Structured output | malformed replies rejected by schema, single corrective retry | 4 |
| G OpenHands | full lifecycle through the backend | 5 |
| H Independent review | planted defect rejected, bound to head SHA | 1.4 + existing auditor |
| I Permissions | unauthorised write refused with a readable reason | 2 |
| J Recovery | kill mid-task, restart, resumes from verified checkpoint | 1.2 + 3 |
| K GitHub delivery | commit → PR → review → merge with evidence | existing (+2) |
| L Cost control | un-attested provider never reached; `cost_usd: null` where unknown | 4 |
| M No regression | full suite + Node suite + offline acceptance + one live cycle | every phase |

DoD: a table in the final report with a link per row and an explicit "not demonstrated" where applicable. No row may be marked passed from a unit test alone.

## Rollback plan

| Change | Rollback |
| --- | --- |
| AI SDK layer | `AI_RUNTIME=python`; no rebuild needed |
| Ledger records | keep `state/task-ledger.json` read-only for one release; reader falls back to it if `state/index.json` is absent |
| Registry | restore the previous `config/repositories.json`; permissions are re-read at claim time |
| Lifecycle states | old readers ignore unknown states; the scheduler never leaves a task in a state the previous version cannot read (transition guard) |
| Alert changes | issues are additive; closing/opening is reversible by hand |
| Execution backend | default remains the Docker backend; OpenHands stays opt-in |

## Known blockers to record now

1. Free-tier quota is the binding constraint; the nightly probe has been red for five days. Any new lane needs headroom, not more retries.
2. GitHub Actions is the only substrate for the core loop, and cron runs are dropped under load (`AGENTS.md`). Until `clock/` becomes a first-class runtime, throughput is capped by a scheduler the owner does not control.
3. `pull_request_review` triggers cannot drive this repository's workflows (nine of nine zero-job failures). Wake paths depend on PR events + `workflow_run` + a manual dispatch per wake-path change.
4. No operator UI exists; the approval queue is a prerequisite for any autonomous action beyond publishing PRs.
5. Two models are required for high-risk independence; if the second lane is unavailable, review must block (existing behaviour) and tasks will queue.

## Explicitly out of scope for this migration

- Rewriting the completion/merge gates.
- Changing merge authority for OpenFooty repositories.
- Removing the football completion seat (recommended later; needs a project-profile decision, D9).
- Any paid provider, hosted gateway, telemetry exporter or new database.
