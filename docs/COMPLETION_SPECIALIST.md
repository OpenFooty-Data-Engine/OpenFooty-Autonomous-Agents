# Data completion seat and investigation routes

The autonomous system has a dedicated, evidence-gated `data_completion` seat. It
finds incomplete football records, investigates public evidence, and returns
validated completion candidates. It cannot write canonical data, propose a code
patch, publish a PR, approve, or merge.

## Role and permissions

`Role.DATA_COMPLETION` permits:

- `READ_REPOSITORY`
- `READ_WORKFLOW_LOGS`
- `WRITE_VALIDATION_REPORT`
- `PREPARE_DECISION_PACKET`

It does **not** permit `PROPOSE_PATCH`, `PUBLISH_PR`, `APPROVE_PR`, `MERGE_PR`,
`MERGE_ELIGIBLE_PR`, or `CHANGE_CONTROL_PLANE`. The patch executor rejects a
`data_completion` task before checkout, and the code-patch agent refuses the
role because it lacks `PROPOSE_PATCH`.

The roster entry uses Gemini Flash as the primary route with a Cloudflare Gemma
fallback. `allocation_problems()` stays empty for the ten-seat roster.

## Scheduled route

`completion_investigation` is the scheduled route. It uses Gemini
`generateContent` with:

- Google Search grounding (`tools: [{"google_search": {}}]`)
- a strict JSON response schema
- the existing free-model allowlist and quota-ledger cooldowns

`generate_gemini_with_model_fallback` removes Live model IDs from every text
route, even if an owner allowlist accidentally contains one. A grounded request
never falls through to a provider that would silently drop the tool.

## Live route

`generate_live_text` is an operator-only, on-demand route. It is not registered
in the roster's scheduled route and is not dispatchable by the coordinator. It
supports:

- Google Search grounding
- one corrective retry for malformed JSON
- fail-closed refusal, timeout, 429, and empty-response handling with cooldowns

Use `python -m openfooty_agents.execution.completion_live_cli item.json` for one
queue item. The result is not committed automatically.

## Worker and budgets

`openfooty_agents.execution.completion_worker`:

- reads a field-level queue
- calls the investigator once per item
- re-validates the evidence envelope locally (defence in depth)
- records `ACCEPT`, `REJECT`, or `ABSTAIN`
- writes `completion_candidates.json` and a run report
- performs no git operation and holds no publisher token

`InvestigationBudget` bounds requests and estimated tokens per run. Budget
exhaustion records `ABSTAINED_<REASON>` for the remaining items instead of
calling the model.

`CompletionInvestigationExecutor` gates the workflow on the `data_completion`
role. It is separate from the patch-PR executor, because a completion run
produces artifacts, not a pull request. The task ledger settles a
`data_completion` task only when the outcome carries a content-addressed
`completion_candidates` artifact; a success boolean or narrative is not enough.

## Workflows

`.github/workflows/completion-investigation.yml` runs daily:

1. Check out the engine read-only.
2. Build the queue with the engine CLI.
3. Run the bounded worker with the grounded Gemini route.
4. Re-validate with the engine contract and write the completeness report.
5. Upload artifacts.
6. Commit candidates only to the `agent-ledger` branch under
   `state/completion-candidates/<run_id>/`, never to `main`.

The workflow uses `GEMINI_API_KEY`, the owner-maintained `GEMINI_FREE_MODELS`
variable, and a read-only engine token. It never holds the engine publisher
token.

## Activation boundary

The football repositories remain paused for patch tasks. This capability writes
candidates only. Promoting a candidate into canonical data stays a separate,
owner-approved step, and the engine workflow's PR publishing requires the
narrowly scoped `COMPLETION_CANDIDATES_TOKEN`.
