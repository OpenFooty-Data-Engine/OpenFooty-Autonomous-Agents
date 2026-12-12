# 1. OBJECTIVE

Identify and plan concrete, high-impact changes that make the OpenFooty autonomous
control plane **faster** (lower per-cycle latency and higher task throughput) and
**more accurate** (correct, consistent, and general completion/review decisions),
without weakening its `$0`-cost and safety invariants.

# 2. CONTEXT SUMMARY

The repository is a serialized, safety-gated multi-agent control plane:

- **Orchestration loop:** `production_cycle.py` runs up to five `run_cycle()` calls
  per workflow run. Each cycle reconciles reviews, scans one task, and dispatches at
  most one task (`runtime.py`, `worker.py`). The workflow (`.github/workflows/coordinator-cycle.yml`)
  is a 2-worker matrix on a 30-minute schedule with a 240-minute timeout.
- **Ledger:** a durable GitHub Contents JSON ledger with compare-and-swap mutations
  (`ledger.py`, `integrations/github_ledger.py`).
- **Reconnaissance:** a mandatory read-only repo scan bound to a commit
  (`recon/scanner.py`), gated by `runtime.scan_next_ready_task_once`.
- **Providers:** stdlib HTTP adapters with quota-aware fallback, cooldowns, and a
  task-aware Gemini router (`providers/http_adapters.py`, `gemini_model_router.py`,
  `cooldowns.py`, `routing.py`).
- **Execution:** model proposes a unified diff (`code_patch_agent.py`,
  `code_patch.py`); host applies it; trusted tests run in a no-network Docker worker
  (`execution/isolated_worker.py`).
- **Completion/review:** two independent GitHub evidence collectors —
  `GitHubCompletionEvidenceReader` (completion gate) and `collect_evidence`
  (merge gate) — plus a model auditor (`autonomous_auditor.py`) and a request
  governor (`github_request_governor.py`).

Constraints: max spend `USD 0`, fail-closed safety, separated credentials, no
secret leakage, and a serialized pilot design. Any speed change must preserve
these invariants; any accuracy change must keep exact-head evidence binding.

# 3. APPROACH OVERVIEW

Prioritize improvements by impact-to-risk. The largest latency and consistency wins
come from **evidence-read efficiency** and **unifying the two GitHub readers**,
because review reconciliation re-reads full PR evidence for every pending/blocked
task every cycle and the completion reader bypasses the request governor's cache and
budget. Next come **bounded parallelism** (multi-task dispatch, parallel audit
batches, recon/checkout reuse, Docker layer cache). Finally, **robustness fixes**
(failure classification, tolerant review parsing, consolidated cooldown state,
fair scheduling) improve decision accuracy.

All concurrency changes are opt-in and bounded, gated behind existing policy, so the
strict serialized safety mode remains the default. Rationale for choosing this
ordering: Phase 1 reduces both API cost and decision divergence with low risk; Phase
2 raises throughput but must be carefully bounded against CAS contention and path
locks; Phase 3 is correctness hardening with minimal surface area.

# 4. IMPLEMENTATION STEPS

## Phase 1 — Evidence-read efficiency and consistency (highest impact, low risk)

**Step 1.1 — Route completion evidence through the request governor with per-cycle caching**
- Goal: stop unmetered, uncached GitHub reads and make evidence collection budget-aware.
- Method: construct `GitHubCompletionEvidenceReader` with a shared `GitHubRequestGovernor`
  and route its `_request`/`_paginated_list` through `governor.lookup/store/reserve`
  (mirroring `GitHubAPI`), so identical GETs within a cycle are served from cache and
  counted against the budget.
- Reference: `integrations/github_completion.py` (`_request`, `_paginated_list`),
  `coordinator/github_request_governor.py`, `coordinator/production_cycle.py` (reader construction).

**Step 1.2 — Cheap change-detection before full evidence reads**
- Goal: avoid 5–7 API calls per pending PR when nothing changed.
- Method: in the reconcile loop, first read one lightweight fact (PR `state`,
  `head.sha`, and `updated_at`) — or use the cached ETag — and skip the full
  `read()` when the head/state is unchanged since the last recorded checkpoint.
  Only re-run full evidence collection when the head, state, or checks change.
- Reference: `coordinator/review.py` (`reconcile` loop over `snapshot.tasks`),
  `integrations/github_completion.py` (`merge_state`, `read`), governor ETag storage.

**Step 1.3 — Unify the two evidence collectors**
- Goal: prevent the completion gate and merge gate from disagreeing.
- Method: extract one shared collection routine (PR, commit tree, compare, check-runs,
  reviews, inline findings, gating-check provenance) used by both
  `GitHubCompletionEvidenceReader` and `collect_evidence`, so identical rules
  (head binding, review selection, provenance filtering) apply everywhere.
- Reference: `integrations/github_completion.py`, `coordinator/github_merge_runtime.py`
  (`collect_evidence`), `coordinator/github_checks.py`.

## Phase 2 — Bounded throughput

**Step 2.1 — Dispatch multiple non-conflicting tasks per cycle**
- Goal: lift the hardcoded one-task-per-cycle ceiling.
- Method: replace `max_concurrent=1` in scanning and dispatch with a bounded,
  policy-controlled value (e.g. 2–3); rely on the existing path-lock reservation and
  `select_ready_tasks` conflict skipping; keep CAS retries and lease semantics.
- Reference: `coordinator/runtime.py` (`scan_next_ready_task_once`), `coordinator/worker.py`
  (`dispatch_once`), `coordinator/scheduler.py` (`select_ready_tasks`, `claim_task`).

**Step 2.2 — Parallelize auditor review batches and provider lanes**
- Goal: cut wall-clock for multi-batch and high-risk reviews.
- Method: run independent diff batches concurrently with a bounded pool; for high-risk
  PRs run the two provider lanes concurrently. Preserve exact-head early-return and
  deterministic aggregation of findings.
- Reference: `coordinator/autonomous_auditor.py` (`audit_and_submit_review`,
  `_partition_review_files`).

**Step 2.3 — Reuse reconnaissance checkouts and reports**
- Goal: avoid a fresh `git clone --depth 1` per scanned task per cycle.
- Method: reuse one checkout per (repository, ref) within a run, and cache scan
  reports keyed by `(repository, head_sha)`; skip rescanning when the queued task's
  base already has a valid report.
- Reference: `coordinator/production_cycle.py` (`reconnaissance`), `coordinator/executor.py`
  (`_git_checkout`), `recon/scanner.py`.

**Step 2.4 — Cache the executor Docker image layers**
- Goal: avoid multi-minute image rebuilds on every run that has queued work.
- Method: add buildx `cache-from: type=gha` / `cache-to: type=gha,mode=max` to the
  build step.
- Reference: `.github/workflows/coordinator-cycle.yml` (build-push-action step).

## Phase 3 — Decision accuracy and robustness

**Step 3.1 — Harden failure classification**
- Goal: reduce misrouting caused by keyword matching.
- Method: prioritize structured HTTP status/provider codes before keyword heuristics;
  order token checks so quota/permission/transient cases are unambiguous; add tests for
  ambiguous messages (e.g. "not configured" vs transient text).
- Reference: `providers/routing.py` (`classify_failure`, `choose_next`).

**Step 3.2 — Tolerate benign auditor JSON variation**
- Goal: avoid false "auditor unavailable" from over-strict parsing.
- Method: accept extra top-level keys and default a missing `findings` to `[]` while
  still validating required fields, severities, and paths.
- Reference: `coordinator/autonomous_auditor.py` (`_parse_review`).

**Step 3.3 — Make high-risk independence enforcement explicit**
- Goal: ensure "independent" review is real or clearly blocked.
- Method: when fewer than two approved providers are configured, fail closed for
  high-risk PRs instead of silently submitting a degraded dual-Gemini review (keep the
  explicit fallback only behind an owner-approved flag).
- Reference: `coordinator/autonomous_auditor.py` (`audit_and_submit_review`,
  `independence_degraded`).

**Step 3.4 — Consolidate cooldown/quota state**
- Goal: stop retrying exhausted providers when the Actions cache is stale/evicted.
- Method: persist generic provider cooldowns in the same durable GitHub ledger used by
  `GitHubQuotaLedger`, so cooldown state survives cache misses and is shared across workers.
- Reference: `providers/cooldowns.py`, `providers/gemini_model_router.py`
  (`GitHubQuotaLedger`), `.github/workflows/coordinator-cycle.yml` (cache steps).

**Step 3.5 — Add scheduling fairness/aging**
- Goal: prevent low-priority starvation and improve predictable progress.
- Method: add a creation/age tiebreaker to the `(priority, task_id)` sort and expose
  queued-age in monitoring.
- Reference: `coordinator/scheduler.py` (`select_ready_tasks`, `Task`), `coordinator/monitor.py`.

## Optional (confirm scope) — Generalize acceptance validation

**Step 4.1 — Replace the hardcoded sandbox acceptance validator**
- Goal: make semantic acceptance verification general rather than keyed to one
  work-item and one AST shape.
- Method: derive the acceptance contract from the task's declared tests/acceptance
  criteria instead of the single `sandbox-acceptance-tests-retry-18` shape and the
  hardcoded repair feedback.
- Reference: `coordinator/executor.py` (`_validate_sandbox_acceptance_patch`),
  `providers/code_patch_agent.py` (`SANDBOX_ACCEPTANCE_REPAIR_FEEDBACK`).
- Note: this is a larger design change and may be intentionally out of scope for the
  pilot; confirm before including.

# 5. TESTING AND VALIDATION

Success is defined by both behavioral correctness and measured improvement, all under
the existing network-restricted test style (`tests/`).

- **Unit/contract tests:** add coverage for governor-backed evidence caching, change
  detection skip logic, unified evidence parity, bounded multi-task dispatch with path
  locks, parallel audit aggregation determinism, hardened `classify_failure`,
  tolerant `_parse_review`, cooldown persistence via the ledger, and scheduling aging.
- **Regression safety:** the full suite (`python -m pytest`) must pass; existing
  offline lifecycle tests (`tests/test_controlled_offline_lifecycle.py`) must still
  prove exact-head settlement.
- **Measured speed signals:** from the governor `snapshot()` metrics, expect fewer
  `requests`, more `cached_reads`, and no `budget_exhaustions` per cycle; fewer GitHub
  calls per pending PR; lower per-run Docker build time; more tasks processed per run.
- **Measured accuracy signals:** no divergence between completion and merge evidence
  for the same head; no false `auditor_model_unavailable` from benign JSON extras;
  high-risk PRs never reported approved without two-provider independence (or are
  explicitly blocked); no retry of a provider whose cooldown is still active.
- **Invariants preserved:** `paid_spend_usd: 0`, separated credentials, no secret in
  logs/context, and completion only on exact-head checks plus independent approval.
