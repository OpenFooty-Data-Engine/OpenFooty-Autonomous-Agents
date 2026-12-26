# Current-state audit — OpenFooty Autonomous Agents — part 2 of 3

Part of [the architecture set](README.md). Component-by-component findings and the duplication register.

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

