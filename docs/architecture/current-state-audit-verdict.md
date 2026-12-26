# Current-state audit — OpenFooty Autonomous Agents — part 3 of 3

Part of [the architecture set](README.md). What is broken, what is missing, what is reusable, the risk and evidence registers, and what the audit changed about the plan.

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
