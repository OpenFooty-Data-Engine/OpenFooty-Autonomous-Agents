# Repository notes for agents

## Layout

- `openfooty_agents/coordinator/` — `production_cycle` entry points: `--cycle`, `--review-open-prs-only`, `--reconcile-merges-only`.
- `openfooty_agents/coordinator/autonomous_auditor.py` — the reviewer. Model passes are Gemini plus Cloudflare; a high-risk change needs both.
- `openfooty_agents/coordinator/review.py` — `reconcile_review_once` settles ledger records from pull request lifecycle.
- `openfooty_agents/providers/` — adapters, role routing, Gemini task-ranked model router, cooldown ledgers.
- `config/agent_roster.json` — per-seat provider and exact `model_id` placement; `tests/test_agent_roster.py` enforces it.

## Model wiring

Model IDs resolve as `secrets.<NAME>_MODEL`, then `vars.<NAME>_MODEL`, then a documented default. Read the secret first: `GEMINI_MODEL` and `CLOUDFLARE_MODEL` are secrets, so a `vars.`-only expression silently falls through to its default.

- Reviewer lanes read `CLOUDFLARE_AUDITOR_MODEL` before `CLOUDFLARE_MODEL`.
- `GEMINI_MODEL` pins the first attempt only when the value is in `GEMINI_FREE_MODELS` and in that task's order; otherwise the task order applies.
- `state/gemini-quota-ledger.json` and `state/provider-cooldowns.json` live on the `agent-ledger` branch, not `main`.

## Review gate

- Merge needs one approving review from a write-access account plus every required check green. Dismissing refuted reviews as admin does not satisfy that gate; the reviewer has to converge.
- A review binds to a commit SHA. Force-pushing a reviewed branch leaves the approval on the old SHA, so the merged head carries no approval and the ledger record fails afterwards. Append commits instead of amending.
- Let the gate merge. An admin merge of a head the gate would refuse leaves a permanently failed record, because the settled evidence is read back against the checkpoint.
- The auditor cannot see code outside its excerpt. If a finding misreads control flow, suspect the excerpt before rewriting the code.
- `pull_request_review` runs of `merge-reconciliation.yml` end in `startup_failure` by design (the workflow declares no such trigger); `tests/` pins that.

## Checks

`python3 -m unittest discover -s tests -q` and `python3 -m ruff check .` both pass on a clean tree.

## Review lanes and quota

- High-risk paths (`.github/`, `config/`, `openfooty_agents/`, `profiles/`, `scripts/`, `credentials/`, `migrations/`, `secrets/`, plus the explicit `high_risk_paths` entries) need both model lanes: Cloudflare answers first, then Gemini. If either lane fails the whole review is deferred. Independence is never traded for throughput; the single-provider path only exists behind `OPENFOOTY_HIGH_RISK_DEGRADED_INDEPENDENCE_APPROVED`.
- Every other change is reviewed by the first lane that answers, so a docs-only pull request lands on Cloudflare alone.
- Free-tier quota is the binding constraint, not the code. `gemini-3.8-flash` reaches its daily cap on most working days; the router then walks down `TASK_MODEL_ORDER["evidence_review"]`. When every candidate is cooling, the dispatch reports `auditor_provider_unavailable_gemini_cooldown` and retries on the next cycle instead of weakening the review.
- The cron schedule is throttled to a handful of runs a day on this repository. To review now, run `gh workflow run independent-review-dispatch.yml`. The reconciliation workflow merges and settles records; it does not submit reviews.
