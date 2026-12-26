# Current-state audit — OpenFooty Autonomous Agents

**Status:** Phase 1 deliverable (audit only; no production code, workflow or dependency was changed).
**Audited revision:** `main` at `3c8e3c46fb06` (committed 2026-12-22, 962 commits total).
**Audit date:** 2026-12-26.
**Method:** read-only inspection of the checkout, `git ls-files`, targeted source reading, one baseline test run, and read-only GitHub API queries (repo metadata, workflow runs, review records, the `agent-ledger` branch, open issues).

Nothing in this document is inferred from a component's name. Every claim carries the file, command or API response that produced it. Claims that could not be checked are listed in [§11 Verified vs unverified](#11-verified-vs-unverified-register) and are not relied on elsewhere.

---

## 1. What this repository actually is

It is not a greenfield scaffold. It is a working, safety-gated autonomous control plane that has been operating against itself and a sandbox repository for roughly three weeks, with a large body of operational knowledge already encoded in `AGENTS.md` (76 dense lines of hard-won failure modes) and 49 documents under `docs/`.

| Property | Value | Evidence |
| --- | --- | --- |
| Default branch | `main` | GitHub API `repos/...` |
| Commits | 962 | `git log --oneline \| wc -l` |
| Tracked files | 291 | `git ls-files \| wc -l` |
| Production Python | 20,806 lines across 79 files | `wc -l` over `openfooty_agents/` + `scripts/` |
| Test Python | 21,935 lines across 90 files | `wc -l` over `tests/` |
| JavaScript | 2,512 lines (`clock/`) | `wc -l` over `clock/` |
| Documentation | 49 markdown files, 3,431 lines | `wc -l` over `docs/` |
| Workflows | 33 files, 10 of them cron-scheduled | `.github/workflows/*.yml` |
| Branches | 30+ topic branches on the remote | GitHub API `branches` |
| Open issues | 115 (109 machine-generated alerts) | GitHub API `issues?state=open` |
| Total workflow runs | 9,907 | GitHub API `actions/runs` `total_count` |
| Language mix | Python (runtime) + JavaScript (Cloudflare Worker) | `pyproject.toml`, `clock/package.json` |
| TypeScript | none | `git ls-files` shows only `clock/package.json`, no `.ts` |

The repository is public (`"private": false`), which matters for provider data policy: repository content sent to a provider is public content today, but the target design must not assume that.

### 1.1 The system already implements most of Part 3's spine

| Directive component | Existing implementation | Status |
| --- | --- | --- |
| Control plane | `openfooty_agents/coordinator/production_cycle.py` (2,067 lines), `runtime.py`, `worker.py` | working |
| Repository intelligence | `openfooty_agents/recon/scanner.py` + mandatory recon gate in `runtime.scan_next_ready_task_once` | working, narrow |
| Task management / durability | `coordinator/scheduler.py`, `coordinator/ledger.py`, `integrations/github_ledger.py` (GitHub Contents CAS) | working |
| Agent workforce | `config/agent_roster.json` (10 seats), `contracts/role_contract.py`, `providers/role_routing.py` | working, 7-seat subset |
| Provider abstraction | `providers/http_adapters.py` (810 lines), `providers/routing.py`, `providers/cooldowns.py`, `providers/gemini_model_router.py` | working |
| Execution sandbox | `execution/sandbox.py`, `execution/isolated_worker.py` (no-network Docker) | working |
| Reviewer | `coordinator/autonomous_auditor.py` (1,028 lines) with separate identity | working, live |
| Evidence gate | `coordinator/completion.py`, `coordinator/merge_gate.py`, `coordinator/github_evidence.py` | working |
| Publisher | `integrations/github_pr_publisher.py` (separate token, after attestation) | working |
| OpenHands | `providers/openhands.py` (395 lines) | tested, disabled, **not wired into dispatch** |
| Monitoring | `coordinator/monitor.py` (GitHub issue alerts), `providers/cost_report.py` | working, leaky |
| Operator interface | GitHub issues + `workflow_dispatch` inputs | **no UI** |
| AI SDK | `ai_sdk` provider entry only (an OpenAI-compatible gateway) | **no AI SDK package** |

---

## 2. Baseline evidence

### 2.1 Test suite

```
$ python3 -m unittest discover -s tests -q
Ran 1203 tests in 73.475s
OK
```

- Local interpreter: Python 3.13.15. CI pins Python 3.12 (`.github/workflows/tests.yml`); `pyproject.toml` targets `py311`. The suite is version-tolerant but is not exercised on 3.11 anywhere visible.
- `ruff` is configured in `pyproject.toml` (critical-error rules only: `E9,F63,F7,F82`) and is **not installed in this environment**, so lint status is unverified locally. `.github/workflows/lint.yml` is the authority.
- The Node side is tested in CI only: `node --test clock/*.test.js` and `clock/coordinator/*.test.js` (7 classes of tests). Node 22 is pinned in `tests.yml`.

### 2.2 Live operation (read from the GitHub API, not from documentation)

| Observation | Value |
| --- | --- |
| Most recent successful coordinator cycle | 2026-12-26 16:07 UTC (`schedule`) |
| Most recent successful merge reconciliation | 2026-12-26 14:28 UTC (`workflow_run`) |
| Most recent successful review dispatch | 2026-12-26 14:27 UTC (`schedule`) |
| Independent auditor approval | `CyGhJa002` `APPROVED` on PR #820, head `521d559…`, 2026-12-22 07:52 UTC |
| Median merge path | PR #820 opened → reviewed → merged in ~5 minutes (documented in `AGENTS.md`) |

The review lane, the merge gate, the durable ledger and the publisher are therefore **live and functioning**, not aspirational.

### 2.3 Durable task ledger (the `agent-ledger` branch)

`state/task-ledger.json` is **1,052,471 bytes** — one JSON blob, read and written through the GitHub Contents API with compare-and-swap.

| Metric | Value |
| --- | --- |
| Tasks | 567 |
| `completed` | 417 |
| `failed` | 150 (26%) |
| Roles | `evidence_review` 534, `engineering` 28, `engineering2` 5 |
| Repositories | this repo 525, `OpenFooty-Agent-Sandbox` 42 |
| Active claims | 0 |

Top `last_error` values:

| Count | Error |
| --- | --- |
| 80 | `Merged pull request lacks valid exact-head completion evidence` |
| 26 | `Merged pull request does not descend from the tested base` |
| 19 | `Published pull request was closed without merge` |
| 6 | `Model proposal rejected by patch contract: …` |
| 6 | `Isolated patch validation or trusted tests did not pass` |
| 5 | `Executor failed (invalid_output)` |
| 3 | `Model proposal did not satisfy the strict patch contract` |
| 2 | `Published pull request was closed without merge; operator se…` |
| 1 | `Published pull request was closed without merge (PR #577)` |

This is the single most useful dataset in the repository. It says the system's dominant failure mode is not coding ability but **evidence bookkeeping at merge time**: 106 of 150 failures (71%) are "the PR merged but the ledger could not prove it was the exact head the gate approved", or "the head no longer descends from the tested base". `AGENTS.md` already explains the mechanism (rebase/force-push, base-tip checkpoint semantics, admin merges) and the repair path.

---

## 3. Component-by-component findings

### 3.1 Control plane

Files: `coordinator/production_cycle.py`, `coordinator/runtime.py`, `coordinator/worker.py`, `coordinator/scheduler.py`, `coordinator/activation.py`, `coordinator/runtime_policy.py`.

Working:

- One workflow run drives up to five sequential cycles; each cycle reconciles reviews, scans one ready task, and dispatches at most one task.
- Activation is mirrored in `config/activation.json` and compared against live repository variables at preflight (`activation.py`), so a mismatch is a reported discrepancy, not a silent default.
- Runtime policy is owner data (`config/runtime_policy.json` / `OPENFOOTY_RUNTIME_POLICY_JSON`) with trusted test commands, timeouts, required checks and per-repository path allowlists. Test commands never come from task text or model output.

Limits that matter for the target design:

- The entrypoint is a single 2,067-line module with CLI modes (`--cycle`, `--review-open-prs-only`, `--reconcile-merges-only`). It is the de-facto controller, but it is also the de-facto scheduler, reconciler and reporter. Any "control plane" work must extend this file's responsibilities carefully rather than add a competing loop.
- The controller is coupled to GitHub as an execution substrate (Actions minutes, 6-minute schedule floats, concurrency-group collisions, dropped cron runs). `AGENTS.md` documents ten cron workflows and observed drops; this is a throughput ceiling, not a bug to patch.
- No explicit planning phase, no per-task budget, no dead-letter queue, no pause/cancel, no operator approval queue (approval exists only as a human merge).

### 3.2 Repository intelligence

`recon/scanner.py` produces a bounded, secret-skipping structural report: file inventory with categories, safe context files (`SAFE_CONTEXT_NAMES`), a scan id, and no code execution. The ledger refuses to run a task without a reconnaissance record bound to the exact base SHA.

What it does not collect, against Part 3.2: no language/framework detection beyond file extensions, no build/test command inference, no CI workflow parsing, no deployment configuration discovery, no issue/PR history, no dependency or security findings, no convention extraction. It is deliberately minimal and size-bounded (`MAX_FILES`, `MAX_FILE_BYTES`, `MAX_CONTEXT_CHARS`).

Coupling: the scanner is generic. The **profiles** around it are not (see §3.9).

### 3.3 Task management and durability

Working: `scheduler.py` defines `Task` with `priority`, `dependencies`, `attempts`/`max_attempts`, `checkpoint`, `reconnaissance_sha`, `reconnaissance_base_sha`, `repair_of`, `role`, `attempt_history`, `created_at`. `ledger.py` adds leases, heartbeats, CAS mutation, expired-claim recovery and encode/decode. `integrations/github_ledger.py` persists it with retries and rate-limit handling.

Gaps against Part 3.3:

- Lifecycle states are a small subset: the ledger stores `queued`/`running`/`awaiting_review`/`completed`/`failed`. There is no `INSPECTING`, `PLANNING`, `TESTING`, `APPROVAL_PENDING` as distinct durable states, and no `PAUSED`/`CANCELLED`/`BLOCKED`/`RETRY_PENDING`/dead-letter distinction.
- No per-task model, provider, token or cost accounting. `Task` has no such fields; `providers/cost_report.py` aggregates per run only, and `providers/investigation_budget.py` budgets only the completion seat.
- No test-result or evidence-reference field. Evidence lives in PR comments/check runs and is re-derived by readers.
- The whole ledger is one JSON object. At 1.05 MB it has already crossed the point where the Contents API's inline content is unusable (PR #816 added a blob read path). Growth is monotonic: nothing is archived or compacted.

### 3.4 Agent workforce and role separation

`config/agent_roster.json` (668 lines) defines 10 seats with primary/fallback model IDs; `contracts/role_contract.py` defines `Role`, `Action`, `ROLE_ACTIONS`, and fail-closed helpers; `providers/role_routing.py` maps seat → allowed providers; `providers/model_allocation.py` derives per-role model order from the roster.

Verified separation properties:

- The auditor is a distinct role with `WRITE_REVIEW_REPORT`/`APPROVE_PR` and no `PROPOSE_PATCH`. `TASK_ROLES` excludes `AUDITOR`.
- The publisher is a distinct process with a distinct token; `github_pr_publisher.py` is imported neither by the patch executor nor by the auditor.
- The completion worker holds no git or publisher credentials (`README.md`, `docs/COMPLETION_SPECIALIST.md`).
- Live evidence: approvals are authored by `CyGhJa002`, not by the identity that pushed the branch.

Gaps against Part 3.4: no Research, Security, Release or Recovery *seat* in the roster (recovery exists as `recovery/repair_planner.py` and `testing_recovery` seat; security exists only as path policy and secret scanning in `central_pr_automation.SECRET_PATTERNS`). "Coordinator" is code, not a model seat.

Inconsistency worth fixing: `config/agent_roster.json` gives the auditor `"write_access": "read_only_comment_or_evidence_packet_no_approval_or_merge"`, while the live lane posts `APPROVED` reviews and the role contract grants `Action.APPROVE_PR`. One of the two descriptions is wrong.

### 3.5 Model providers, routing, quota, fallback

This is the most mature subsystem.

- `http_adapters.py` implements stdlib-only adapters for `gemini`, `cloudflare`, `nvidia`, `kilo`, `openrouter`, `runcrate`, `ai_sdk`; `kimi`, `deepseek`, `zai` are explicitly disabled under the zero-cost policy.
- Every provider requires an explicit owner attestation before use (`ZERO_COST_CONFIRMATION_ENV`), and gateway providers additionally require an exact free-model allowlist (`*_FREE_MODELS`). NVIDIA also requires a data-policy attestation. Credentials alone authorise nothing.
- `routing.py` classifies failures by status code first, message text second, with documented tie-breaks (403 vs 429, 400 malformed vs schema-invalid).
- `cooldowns.py` and `provider_quota.py` implement transient/daily cooldowns and daily request budgets, persisted in `state/provider-cooldowns.json` and `state/gemini-quota-ledger.json` on the ledger branch.
- `gemini_model_router.py` ranks free Gemini models per task and walks the order on quota exhaustion.
- `generate_with_fallback()` never adds a provider that the caller did not name — there is no "try anything" path, which is exactly the Part 4.3 property.

Gaps against Part 4: routing input is essentially `(role, task-name, provider order)`; there is no capability tier, no context-length or cost dimension, no per-task budget, and no routing-decision log beyond per-provider counters (`provider_usage_snapshot`). Cost reporting is "zero by construction" (`cost_report.py`), which satisfies the $0 policy but cannot represent unknown cost.

Evidence that the lane is constrained in practice: the nightly `provider-smoke-matrix.yml` has failed five consecutive days (2026-12-22 → 2026-12-26) at the step *"Prove one configured model answers the reviewer schema"*. `AGENTS.md` explains that free-tier quota is the binding constraint and that `gemini-3.8-flash` hits its daily cap on most working days.

### 3.6 Execution, isolation and test integrity

- `code_patch.py` parses a strict unified-diff contract (size, forbidden paths, summary length).
- `sandbox.py` applies a validated patch to a prepared checkout and runs **only** owner-declared trusted commands (`_ALLOWED_TEST_EXECUTABLES`).
- `isolated_worker.py` runs the apply+test step in a disposable Docker container: no network, no credentials, read-only root, bounded resources, writable checkout mount.
- `test_integrity.py` rejects patches that remove test methods, reduce assertions, add tautological assertions or skip tests.
- `coordinator/acceptance.py` implements declared acceptance contracts (required tests, preserved tests, required fragments, required imports) — checked before publishing, with generated repair feedback.

Gaps: acceptance contracts are declared per work item in `config/runtime_policy.json` (only one exists, `sandbox-acceptance-tests-retry-18`); a work item with no contract gets no semantic check (explicitly warned about in `AGENTS.md`). The isolated image preinstalls dependency sets for two Python repositories, so "any framework" is not yet true at the execution layer.

### 3.7 Review, evidence and merge

- `completion.py` defines the completion packet: tested tree == published tree, every required check green on the same head, an independent auditor approval on that exact SHA, no draft.
- `github_evidence.py` centralises check-run and reviewer selection for both gates.
- `merge_gate.py` is a fail-closed dry-run evaluator with allowlists, required checks per repository, reviewer logins and thread state.
- `github_merge_runtime.py` executes the gate with live evidence, publisher credentials, ruleset blocker inspection, and bounded waiting inside its own run for a review-app check that no event reports.
- `autonomous_auditor.py` runs dual model lanes for high-risk paths, binds findings to the head SHA, and blocks the record when independence is degraded (unless an owner flag permits it).

Gaps against Part 8: two collectors still exist (`integrations/github_completion.py` and `github_merge_runtime.collect_evidence`), which the repository's own working plan already identifies as a divergence risk (`.agents_tmp/PLAN.md` step 1.3). Review records are immutable and generation-suffixed, so a rebase mints a new record instead of invalidating in place — correct, but it is the mechanism behind the 80 "lacks valid exact-head evidence" failures.

### 3.8 GitHub delivery and identities

Publisher separation, reviewer separation and merge-credential verification workflows all exist (`verify-auditor-credential.yml`, `verify-cyber-ghorst-publisher.yml`, `verify-primary-publisher-credential.yml`, `verify-merge-credential.yml`, `publisher-identity-diagnostics.yml`). Tokens are never in the tree: a pattern scan (`ghp_`, `ghu_`, `github_pat_`, `sk-…`, `AIza…`, PEM blocks) over all tracked files matched only detector regexes and test fixtures.

### 3.9 Repository authorisation — the main structural block for Part 6

`contracts/role_contract.py`:

```python
ALLOWED_REPOSITORIES = frozenset({...five OpenFooty repositories...})
ALLOWED_ORGANIZATIONS = frozenset({"OpenFooty-Data-Engine"})   # line 103
REVIEW_ONLY_REPOSITORIES = frozenset({"OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"})
```

`policies/access_policy.py` hardcodes four profiles (`APP_PROFILE`, `SANDBOX_PROFILE`, `ENGINE_PROFILE`, `ACTIONS_PROFILE`) naming specific files such as `scripts/cloud_agent/patch_agent.py`. `coordinator/runtime_policy.py` falls back to a generic profile when `allowed_paths` is supplied for an unknown repository — so **execution** can accept an unrelated repository, while **authorisation** cannot: `is_allowed_repository()` requires the owner to be in `ALLOWED_ORGANIZATIONS`.

That is the concrete, minimal change point for universal repository access: replace the two hardcoded sets with a registry file (adding repositories and per-repository permissions), and keep the fail-closed behaviour for anything absent from it.

### 3.10 Domain coupling

Domain-specific code exists, but it is confined:

- `execution/completion_worker.py` (889 lines), `execution/evidence_extraction.py`, `execution/completion_kpi.py`, `execution/completion_live_cli.py` — football record completion (kickoff times, fixtures, scores).
- `integrations/snapshot_compatibility.py` — canonical CSV artefact compatibility between the two football repositories.
- `profiles/football-prediction-app/` — a project profile.
- `README.md` opens by describing the runtime as serving "the OpenFooty projects".

None of these block general-purpose operation, but the completion seat is scheduled on a cron (`completion-investigation.yml`) inside the same repository. If the platform must be domain-independent, this seat should migrate to a project profile, not remain in the shared runtime.

### 3.11 Operator interface

There is none beyond GitHub: `workflow_dispatch` inputs, ledger-backed issue alerts, and PR links. No dashboard, no approval queue, no phone-friendly view. Issue volume shows the failure mode: 115 open issues, 109 of them `[Agent Alert]`, oldest from 2026-12-13, plus five near-duplicate OpenCode release issues (#725, #733, #762, #769, #822) because the watcher opens a new issue per release instead of updating one.

### 3.12 OpenHands

`providers/openhands.py` is a well-documented adapter (start one conversation, poll bounded, read the newest `MessageEvent`, return the reply as an **untrusted proposal**), covered by `tests/test_openhands_agent.py` (466 lines). It is `"enabled": false` in the roster, absent from `role_routing.providers_for_role`, never a reviewer lane, and **not referenced by the coordinator's dispatch path**. Its own doc states it "is not wired into autonomous dispatch".

So Part 5's adapter largely exists; what is missing is wiring, an MCP evaluation, and the guarantee that the runtime stays replaceable once wired.

---

## 4. Duplication

| Duplicate | Where | Consequence |
| --- | --- | --- |
| Two GitHub evidence collectors | `integrations/github_completion.py` vs `coordinator/github_merge_runtime.collect_evidence` | gates can disagree; already identified in `.agents_tmp/PLAN.md` |
| Provider-order knowledge in six places | `role_routing.py`, `model_allocation.py`, `qualification.py`, `readiness.py` (`PROVIDER_REQUIREMENTS`), `completion_route.py`, `agent_roster.json` | adding a provider means touching all six; `tests/test_role_routing.py` pins the duplication |
| Python ledger and JS ledger | `coordinator/ledger.py` vs `clock/coordinator/ledger.js` | deliberate parity (shadow mode), two implementations to keep honest |
| Per-cycle git checkout | `coordinator/executor.py` (`_git_checkout`) per task | re-clones per scanned task (`.agents_tmp/PLAN.md` step 2.3) |
| Per-task recon vs per-ref recon | `runtime` rescans what a previous cycle already scanned | extra cost, no correctness gain |

---

## 5. Broken or failing right now

1. **Nightly provider smoke matrix** — five consecutive failures, at "Prove one configured model answers the reviewer schema". A required-looking check that never goes green trains operators to ignore red.
2. **Alert backlog** — 109 open `[Agent Alert]` issues; the monitor's own documentation says alerts close when the task leaves the alert state, which plainly is not happening at the volume produced. No dedupe across generations (`external-pr-review-…-<sha>` creates one per generation), no severity, no retention.
3. **Ledger scale** — 1.05 MB single blob, 567 records, monotonic growth; the read path had to be changed once already (#816). Every cycle pays for the whole document.
4. **Evidence bookkeeping at merge** — 106 of 150 failures. Documented cause (rebase/force-push, base-tip checkpoints, admin merges). Not a mystery, but unfixed.
5. **`pull_request_review`-triggered runs** — nine of nine ended in a zero-job `startup_failure` (`AGENTS.md`); the trigger is retained only because a test pins it.
6. **Schedule dependence** — ten cron workflows; observed drops under load (`AGENTS.md`). Core liveness depends on a scheduler the owner does not control.

---

## 6. Missing against the directive

| Directive requirement | State | Evidence |
| --- | --- | --- |
| Repository authorisation registry with add/remove and per-repo permissions | absent | hardcoded sets, §3.9 |
| Repository inventory, discovery and Mode-B selection | absent | no discovery code; runtime policy is a static map |
| Opportunity identification (issues, stale PRs, defects) for selection | absent | `issue_intake.py` parses issue forms for *submitted* tasks only |
| Explicit planning phase with a model-authored plan | absent | `scheduler.split_task` is deterministic splitting |
| Tool registry with per-agent tool permissions | absent | tools are implicit code paths; `role_contract.Action` is the closest thing |
| Structured schemas for plans, research, evidence, test results, handoffs | partial | `_REVIEW_SCHEMA`, `_PATCH_PROPOSAL_RESPONSE_SCHEMA`, handoff manifest; no library-level validation, no plan/research/test schemas |
| Per-task usage/cost accounting and task budgets | absent | §3.3 |
| Operator UI (phone-friendly, approvals, provider health) | absent | §3.11 |
| Recovery seat and dead-letter handling | partial | `repair_planner.py`, expired-claim recovery; no dead letter, no failure taxonomy persisted |
| Provider-agnostic AI infrastructure layer | partial | Python adapters are provider-neutral but not an SDK layer; `ai_sdk` is only a gateway name |
| Cross-language execution | partial | isolated image preinstalls two Python repos' dependencies |

---

## 7. Reusable without redesign

These are the assets the target architecture should build on, not replace:

1. `contracts/role_contract.py` — role/action primitives, fail-closed helpers.
2. `coordinator/ledger.py` + `integrations/github_ledger.py` — CAS ledger, leases, recovery.
3. `providers/routing.py` + `cooldowns.py` + `provider_quota.py` — failure classification, cooldowns, budgets.
4. `providers/http_adapters.py` — the zero-cost gate and allowlist logic, which any new AI layer must respect rather than bypass.
5. `execution/sandbox.py` + `isolated_worker.py` + `test_integrity.py` — the trust boundary around model output.
6. `coordinator/completion.py` + `merge_gate.py` + `github_evidence.py` — exact-head evidence semantics.
7. `coordinator/autonomous_auditor.py` — dual-lane independent review with SHA binding.
8. `integrations/github_pr_publisher.py` — separated publisher.
9. `recon/scanner.py` — bounded, secret-safe inspection.
10. `clock/` — durable JS ledger and scheduler parity for an eventual non-Actions runtime.

## 8. Must be redesigned (not patched)

1. **Authorisation**: hardcoded organisation/repo sets and per-repo profiles → a registry with explicit permissions, reviewable as data.
2. **Ledger storage**: one 1 MB JSON document → per-task records (or a sharded/archived model) with a stable index, preserving CAS and lease semantics.
3. **Task lifecycle**: five states → the directive's lifecycle plus BLOCKED/RETRY_PENDING/CANCELLED/PAUSED, each with a durable transition record.
4. **Model layer**: seven ad-hoc provider-order lists and per-module HTTP code → one provider registry + router, with AI SDK as an optional implementation of the transport/generation layer, never the owner of permissions or task state.
5. **Alerting**: one issue per event → alert identity, dedupe, escalation, auto-close, retention.
6. **Evidence readers**: two collectors → one.

## 9. Shadow work already in flight

`.agents_tmp/PLAN.md` (tracked, 184 lines) is a prioritised optimisation plan: evidence-read efficiency, bounded parallelism, failure-classification hardening, tolerant auditor JSON parsing, cooldown persistence, scheduling fairness. Much of it is still unstarted. The target architecture below deliberately reuses its Phase-1 items instead of inventing a parallel backlog, and its checkpoint semantics are the reason "make the ledger per-task" must not break `reconnaissance_base_sha` / `repair_pr_base_sha` semantics.

## 10. Risk register

| Risk | Severity | Mitigation direction |
| --- | --- | --- |
| Free-tier quota exhaustion silently reduces review lanes | high | keep fail-closed independence; per-task budgets; routing log |
| Ledger blob growth breaks every cycle at once | high | shard/compact before adding features |
| GitHub Actions is the only execution substrate | high | keep `clock/` parity path; AI layer must not assume Actions |
| Domain seat inside shared runtime | medium | move football completion to a project profile |
| Alert noise hides real failures | medium | alert identity + auto-close |
| AI SDK becomes the implied authority for routing/permissions | medium | sidecar contract: Python owns policy, SDK owns transport |
| Adding a TS package complicates a Python-first CI | medium | one extra job, pinned versions, no root package.json coupling |

## 11. Verified vs unverified register

Verified by direct inspection or execution:

- test suite result, file/line counts, workflow inventory, config contents, role/allowlist code, roster contents, ledger contents and statistics, live workflow runs, live auditor approval, open-issue composition, secret scan, provider tables and gates, absence of TypeScript and of an AI SDK package.

Unverified / not relied upon:

- Actual current state of the owner's GitHub secrets and variables (only the names are in the tree). `config/activation.json` says production dispatch is enabled; CI preflight is the authority and was not executed here.
- Whether `lint.yml` passes at this commit (ruff unavailable locally).
- Whether the node tests pass at this commit (not executed locally; CI-only).
- The exact number of live free-tier quota headroom per provider.
- Any claim about another repository's (e.g. `OpenFooty-Agent-Sandbox`) current contents; not cloned during this audit.
- The behaviour of `pull_request_review` triggers and cron drops: taken from `AGENTS.md`'s recorded observations, not reproduced here.

## 12. What this audit changes about the plan

The directive assumes a repository that needs to be built up. The repository is already a functioning, evidence-gated autonomous pilot. Therefore:

1. Part 4 (AI SDK) is an **addition of a shared generation layer**, not an integration into an empty system.
2. Part 5 (OpenHands) is **wiring an existing, tested, disabled adapter**, not writing one.
3. Part 6 (universal repositories) is the largest genuine gap, and it is a **small, surgical change** (registry + permission model) plus a **large amount of hardening** (per-repo inspection depth, per-language execution images).
4. Part 11 (operator visibility) has no foundation at all and should be sequenced last.
5. Reliability work (ledger scale, failure taxonomy, alert lifecycle) should come **before** new capability, because every new seat multiplies the failure bookkeeping that is already the dominant failure mode.
