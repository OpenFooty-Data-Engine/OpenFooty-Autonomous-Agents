# Repository notes for agents

## Layout

- `openfooty_agents/coordinator/` — `production_cycle` entry points: `--cycle`, `--review-open-prs-only`, `--reconcile-merges-only`.
- `openfooty_agents/coordinator/autonomous_auditor.py` — the reviewer. Model passes are Gemini plus Cloudflare; a high-risk change needs both.
- `openfooty_agents/coordinator/review.py` — `reconcile_review_once` settles ledger records from pull request lifecycle.
- `openfooty_agents/coordinator/github_evidence.py` — shared authoritative check-run and reviewer selection used by both the completion and merge gates; change it once, not in each reader.
- `openfooty_agents/providers/` — adapters, role routing, Gemini task-ranked model router, cooldown ledgers.
- `openfooty_agents/providers/openhands.py` — OpenHands agent runtime (a conversation, not a chat completion): one bounded task, untrusted reply, never a reviewer lane. See `docs/OPENHANDS_AGENT.md`.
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
- Review is ordered from the open pull-request list, not from the ledger and not from check status: `--review-open-prs-only` reviews a head whose checks are queued, failing, or whose base moved. The merge gate keeps its own green-check and base-bound-run requirement, so reviewing early cannot land anything early.
- Read `review_orders` and `review_order_counts` in the dispatch output before assuming a pull request was reviewed. `review_not_ordered` (including a provider cooldown) and `empty_body_approval` fail the run on purpose; `draft_not_reviewable`, `waiting_for_allowed_base_branch`, `not_open` and `already_reviewed` do not.
- Check a review's body through the REST field `body`, not through `gh pr view --json reviews`, which reports `commitId: null` for reviews whose `commit_id` is in fact set. An approval whose body is empty states nothing: read the diff yourself rather than treating the checkmark as evidence. `stored_body_empty` in the dispatch output separates a body the API dropped from one that was never built.

## Acceptance contracts

- Semantic acceptance checks are declared in `config/runtime_policy.json` under the repository's `acceptance_contracts`, keyed by work item id. There is no hardcoded per-item validator any more; a work item with no contract gets no semantic check, so do not read "no contract" as "checked".
- A contract is checked before publishing: paths outside `target_paths`, a missing required test, a test whose assertions are all literals, a missing fragment, a rewritten preserved test, or a missing import all fail the attempt and feed generated repair text back to the model.
- A malformed contract fails policy loading, and a contract targeting a path outside `allowed_paths` is rejected.

## Measuring the loop

`controlled-live-provider-smoke.yml` mode `round_trip` drives engineering → review → correction → tests → re-review against a fixture with a planted defect. `qualified` requires four things, not an average: the patch applied, the trusted tests passed, the reviewer rejected a deliberately broken diff, and the final review was clean. A run that applies a patch and approves a broken diff has measured nothing. The apply and test stages use the production `prepare_patch_in_checkout` and `run_trusted_tests_on_prepared_checkout`, so a failure means execution would fail too.

## Checks

`python3 -m unittest discover -s tests -q` and `python3 -m ruff check .` both pass on a clean tree.

## Review lanes and quota

- High-risk paths (`.github/`, `config/`, `openfooty_agents/`, `profiles/`, `scripts/`, `credentials/`, `migrations/`, `secrets/`, plus the explicit `high_risk_paths` entries) need both model lanes: Cloudflare answers first, then Gemini. If either lane fails the whole review is deferred. Independence is never traded for throughput; the single-provider path only exists behind `OPENFOOTY_HIGH_RISK_DEGRADED_INDEPENDENCE_APPROVED`.
- Every other change is reviewed by the first lane that answers, so a docs-only pull request lands on Cloudflare alone.
- Free-tier quota is the binding constraint, not the code. `gemini-3.8-flash` reaches its daily cap on most working days; the router then walks down `TASK_MODEL_ORDER["evidence_review"]`. When every candidate is cooling, the dispatch reports `auditor_provider_unavailable_gemini_cooldown` and retries on the next cycle instead of weakening the review.
- A failure code names the lane that reported it, then every provider it tried: `auditor_provider_unavailable_gemini_transient_gemini_cooldown` means Gemini text failed transiently and the fallback's failure is reported as a Gemini cooldown. The Gemini Live endpoint only rescues Gemini and Google-adjacent lanes, so a distinct reviewer such as NVIDIA is never served by it. Read the segment after the lane name before blaming the lane's own quota.
- `merge_reconciliation_failed_<Class>` used to be the whole message for every outage; the merge runtime's fixed snake-case messages are now appended, so `github_api_transport_error` and a missing review checkpoint are distinguishable.
- The cron schedule is throttled to a handful of runs a day on this repository. To review now, run `gh workflow run independent-review-dispatch.yml`. The reconciliation workflow merges and settles records; it does not submit reviews.
- The NVIDIA free allowlist is a repository variable (`NVIDIA_FREE_MODELS`), not a file, so a roster change and the allowlist can disagree without any diff showing it. `model_allocation._roster_allowlist` only allocates `candidate_for_*` and `verified_live_*`, so a model stuck on an `unavailable_*` status is invisible to the router no matter what the allowlist says.
- Verify a model the way the auditor uses it: `generate_with_fallback(("nvidia",), prompt, model_overrides={"nvidia": model}, response_schema=autonomous_auditor._REVIEW_SCHEMA, response_mime_type="application/json")`, then pass the reply through `_parse_review`. A plain chat answer proves nothing about the review lane.
- The gate runs the workflow from `main`, so a change to the workflow that gives the auditor the owner's `OPENFOOTY_HIGH_RISK_DEGRADED_INDEPENDENCE_APPROVED` cannot be reviewed by the thing it repairs: every high-risk PR fails with `high_risk_independence_degraded` before review is ordered. Check that wiring before assuming a review refusal means the change is wrong.
- A reasoning model can spend the whole completion budget before emitting a single JSON character. On NVIDIA, a 9.5k-character review prompt returned 4096 reasoning tokens and an empty `content` field, which surfaces as `nvidia_invalid_output`; the same prompt answers in about 2s with `chat_template_kwargs: {"enable_thinking": false}`, which the NVIDIA JSON path now sends. A short synthetic probe hides this, so qualify a reviewer on the prompt the auditor actually sends.
- The decider (`nvidia_decisions.assess`, `NVIDIA_DECIDER_ENABLED`) is off by default and only reads the endpoint when the flag, both attestations and a `NVIDIA_FREE_MODELS` entry naming `perplexity-ai/pplx-decider-v1.3` are all present; an empty allowlist refuses it, as it refuses every chat model. With it on, a high-risk approval that both lanes already cleared waits another 15.8-40.1s for the answer (60s budget, `NVIDIA_DECIDER_TIMEOUT_SECONDS` to change it), and every reading is written into the review body as `Decider: ...` so a later reader can tell off from unknown from safe.
- After a decider timeout the rest of the process skips it for 15 minutes and reads `cooling down after a timeout`. The cooldown is process state, so it resets every workflow run; a test that times the decider out must reset `nvidia_decisions._LAST_TIMEOUT`.

- Two review paths exist and only one of them was plumbed when acceptance criteria were first added. `production_cycle --review-open-prs-only` (the scheduled dispatch) orders reviews through `_order_open_pull_request_reviews` straight from the open pull-request list and never enters `_reconcile_review_candidate`. Anything that must reach the auditor on the scheduled path has to be passed into the ordering function too.
- A review checkpoint records `base.sha`, which is the base branch tip at review time, not the commit the head was branched from. Review a branch that is behind `main` and the checkpoint names a base the head does not contain, so the completion reader reports `PR commit parent does not match the tested review checkpoint` and blocks the record. `mergeable_state` reads `unstable` rather than `behind` whenever a check is still running, so the existing branch-update branch in intake does not fire; rebase the branch and push a new head, which registers a new evidence generation.
- A blocked review record is immutable, so a new head for the same pull request appends a generation-suffixed record (`external-pr-review-<repo>-<n>-<sha256[:16]>`) rather than rewriting it. If the intake reads a stale head it dedupes against the blocked checkpoint, registers nothing, and the run then fails with `review_queue_invariant_violation` (open pull requests but no ledger candidates). Re-running after GitHub's pull-request view catches up clears it.

- A test file can pass while whole classes inside it never run. A `"""` literal in `tests/test_production_cycle.py` lost its closing quotes in a merge, so `AuditorReviewReconciliationCliTests`, `SafeReconciliationDiagnosticTests` and `ExternalReviewLedgerGenerationTests` became string content for several days and the suite reported success without them. When a test class is added, check that it is importable: `python -c "import tests.<module> as m; print(m.<Class>)"` fails loudly, while `unittest discover` stays quiet. The same literal swallowed three tests that had already drifted out of date.
- A record blocked by moved evidence can be recovered without a new generation. `_append_external_review_candidate` returns the first stale-evidence block to the queue when intake rebuilds that exact checkpoint from the live head, which is the case after a rebase restores the recorded tree. `is_stale_evidence_review_block` lists the qualifying prefixes; a verdict such as unresolved threads still blocks, and duplicate generations stay blocked as history.
- The merge gate authorises from live evidence, not from the ledger. A pull request whose review record is blocked can still merge once an exact-head approval exists, and the blocked record then settles on the next reconcile. A ledger record is bookkeeping about one evidence generation, so `failed` on an old record next to a merged pull request means that generation became unverifiable, not that the merge was wrong.
- The review body reports every lane. `criteria_assessment` used to come from the first non-empty lane, so a `request_changes` body could hide the criterion the other lane rejected; lanes that agree still print one block, and `criteria_unmet` is the union.
- `pull_request_review` cannot drive this repository's workflows: nine of nine runs of that event ended in a zero-job `startup_failure`. The trigger stays because `test_reconciliation_trigger_policy` requires it. Do not read a red run on that event as a broken gate.
- Nothing here can rely on the schedule alone. Ten workflows use cron, four of them every 10 or 15 minutes, and GitHub drops scheduled runs under that load: the gate's own `7,22,37,52` slots produced no run between 01:37 and 02:38 while a sibling's `*/10` fired normally. Every stage needs an event that fires when its input changes, and cron is only the recovery path.
- The wake chain is: a pull request event starts `Independent PR review dispatch`; its completion wakes the gate through `workflow_run`; the gate registers what it finds and dispatches the review workflow when its own run registered a candidate; and the external review app's `check_suite` wakes the gate for the last check a high-risk merge waits on. Each hop terminates because a record already in `awaiting_review` or `completed` for the same checkpoint is never re-registered, so the follow-up pass registers nothing and dispatches nothing.
- A concurrency group is keyed by name across workflows, not per workflow. `independent-review-dispatch.yml` and `merge-reconciliation.yml` shared `openfooty-automatic-merge-reconciliation`, and GitHub keeps one running and one pending run per group, so each evicted the other's queued run: nine of nine cancelled runs in one hundred were one of the two, including a merge dispatched by hand that never started. One group per workflow unless two runs of *different* workflows must serialize, which is almost never.
- A check from a review app is not a workflow run, so `workflow_run` cannot see it finish. The gate also subscribes to `check_suite: [completed]` and accepts `github.event.check_suite.app.slug == 'kilo-code-bot'` with a successful conclusion; filtering by app keeps ordinary pushes from starting it. Without that, an approved and clean pull request waits for a cron slot that may never come, because the merge is only blocked by `High-risk check is not complete on exact head: Kilo Code Review`.
- `python -m ... | tee file` reports `tee`'s exit status, so a failing gate would pass its step. Every step that pipes its JSON somewhere sets `set -o pipefail` first.
- A workflow change takes effect only for events after it reaches `main`, so the run that installs a new wake trigger cannot be woken by it. Expect to dispatch the gate by hand exactly once per wake-path change, and verify the path on the next pull request.

