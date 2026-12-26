# Current-state audit — OpenFooty Autonomous Agents

**Status:** Phase 1 deliverable (audit only; no production code, workflow or dependency was changed).
**Audited revision:** `main` at `3c8e3c46fb06` (committed 2026-12-22, 962 commits total).
**Audit date:** 2026-12-26.
**Method:** read-only inspection of the checkout, `git ls-files`, targeted source reading, one baseline test run, and read-only GitHub API queries (repo metadata, workflow runs, review records, the `agent-ledger` branch, open issues).

This part holds the introduction, baseline evidence and the restated system. The findings, registers and verdict continue in the sibling parts listed in [README.md](README.md).

Nothing in this document is inferred from a component's name. Every claim carries the file, command or API response that produced it. Claims that could not be checked are listed in [§11 Verified vs unverified](current-state-audit-verdict.md#11-verified-vs-unverified-register) and are not relied on elsewhere.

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

