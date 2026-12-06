# Remote AI coding agent — setup

## Delegated engineering authority

The on-demand cloud coding agent runs in GitHub Actions using Cloudflare Workers
AI model @cf/zai-org/glm-4.7-flash. It checks out both coordinated repositories.
The model process receives no GitHub token and has no arbitrary shell access.
A separate publisher performs narrowly scoped GitHub operations from a validated
patch.

Project mode grants broad engineering authority across both repositories:
application and engine source, providers/adapters, tests, documentation,
ordinary configuration, and ordinary CI/workflow files. The agent can create
branches and PRs, run fixed offline validation, and automatically merge
eligible changes after exact-file, provenance, and CI checks pass.

The model cannot change its own cloud-agent control plane or security scripts.
Credentials/secrets, dependency manifests and lockfiles, deployment permissions,
migrations, generated datasets/reports/diagnostics, and live database state
remain protected. Natural collection, fixture discovery, prediction, and
training remain disabled unless separately authorized.

## Three-role agent system — staged architecture

### Required roles

1. **Engineering** — proposes implementation patches, runs the fixed offline
   test profile, and publishes bounded PRs through the existing publisher.
   It cannot change its own control plane, secrets, credentials, protected
   permission gates, or owner-signoff verifier.
2. **Independent auditor** — receives an immutable engineering PR snapshot
   (repository, PR number, head SHA, changed-file manifest, test evidence).
   It has read-only repository and workflow-log access. It independently
   checks scope, provenance, tests, regressions, security boundaries, and
   cross-repository contract compatibility. It cannot push commits, edit
   files, approve or merge PRs, or alter engineering's patch.
3. **Evidence and owner-review** — gathers source-backed evidence, reconciles
   data-quality findings, and prepares a concise decision packet with
   SUPPORTED, REJECTED, or HOLD findings, evidence references, uncertainty,
   and requested owner decision. It cannot change project code, sign as the
   owner, or merge. It pauses until the owner makes the specific decision.

### Required orchestration contract

- Each role has a distinct validated command/entry point, role identity,
  queue, concurrency group, permission policy, and terminal notification.
  Role selection is validated in code; a prompt or label alone is not an
  authorization boundary.
- The engineering, auditor, and evidence-review queues are isolated. Work is
  handed off using immutable run/PR/commit identifiers and versioned evidence
  manifests; downstream roles must reject stale or changed head SHAs.
- The normal sequence is engineering proposal → independent audit →
  evidence/owner-review packet → explicit owner decision. Independent,
  read-only evidence gathering may run alongside engineering when it does not
  depend on the unreviewed patch. Audit must not be represented as complete
  before it has inspected the exact PR head SHA.
- Auditor findings are returned to engineering as a review report, not as
  direct edits. A failed or HOLD audit blocks promotion to owner review until
  resolved or explicitly dispositioned by the owner.
- The evidence-review role pauses at the owner-decision boundary. Only a
  separately authenticated owner action can authorize a specific approval or
  merge. The agent cannot manufacture, replay, or infer that authorization.
- Free-tier usage is bounded: cap simultaneous model calls (initial target:
  two), enforce request/time budgets, and fail closed when quota is exhausted.
  Do not enable paid overage or automatic billing. Queue items remain pending
  or terminally failed with a reason; no silent unbounded retry loop.
- Every role emits a terminal result (success, rejected, blocked, or failed)
  with run ID, repository, commit/PR identity where applicable, evidence
  locations, and a user-visible notification. Handoffs are idempotent.

### Current implementation status — do not overstate

The current workflow is still a **single engineering pipeline**. Its
`.github/workflows/cloud-ai-agent-pr-only.yml` has one shared non-scheduled
concurrency group, one request resolver, one patch generator, one publisher,
and one conditional merge stage. The model is Cloudflare-backed and receives
no GitHub token; the publisher and owner-signoff scripts perform GitHub writes
outside the model process.

The auditor and evidence-review roles are **not operational yet**. There are
no separately enforced role queues, no auditor-only read-only execution path,
and no evidence-review owner-pause/resume state machine in the current
workflow. Documentation and contract tests in this section are a design
baseline, not proof of deployed role isolation.

### Minimum protected implementation work still required

1. Add a role-aware request schema and parser with a closed allowlist of role
   names, task types, repository scope, and immutable handoff identifiers.
2. Add separate engineering, auditor, and evidence-review workflow entry
   points with distinct concurrency groups and queue/state keys. Preserve a
   shared global free-tier inference semaphore so isolated queues cannot
   exceed the total model-call budget.
3. Enforce permissions in workflow/job tokens and publisher code: auditor gets
   read-only contents/actions access and no write-capable token; evidence
   review gets only the minimum read/report capability; only engineering's
   validated publisher can create bounded implementation PRs.
4. Add immutable handoff manifests, stale-SHA rejection, idempotency keys,
   bounded retries, terminal state records, and role-specific notifications.
5. Add an evidence-review state machine that records the exact pending owner
   decision and resumes only on a separately authenticated owner action.
6. Add integration tests proving the three paths execute independently and
   that prohibited cross-role actions fail closed. Do not enable a role merely
   because its documentation or unit tests exist.

All workflow/control-plane changes remain protected by the existing
SHA-bound owner-signoff process. This staged design does not grant the agents
additional owner authority or relax existing project restrictions.

## Owner sign-off for workflow changes

Ordinary CI/workflow files can be proposed, but workflow-file PRs are never
auto-merged. After reviewing the exact PR diff and head commit, explicitly
authorize the merge with an SHA-bound comment.

For a workflow PR in the public app repository, post this on that PR:

    /cloud-agent signoff merge <exact-40-character-head-sha>

For a workflow PR in the private engine repository, post this on any pull
request in the public app repository as the control surface:

    /cloud-agent signoff merge engine <engine-pr-number> <exact-40-character-head-sha>

The separate owner-signoff workflow verifies the comment author is
jacksonader003-ship-it, the target repository and PR are correct, the exact
head SHA matches, the PR is an agent-generated project-mode proposal, every
changed file is in the project allowlist, and every PR workflow completed
successfully. It then merges only that exact SHA using the owner-authorized
GitHub token. The model cannot issue the command, read the token, or approve
its own request. The sign-off comment and merge are auditable GitHub events.

This is an explicit owner instruction recorded as a PR comment, not a GitHub
APPROVE review: GitHub does not allow an account to approve its own PR. The
merge is attributed to the account that owns the fine-grained token.

## Access modes

- Test-only mode: up to five Python test files; remains narrow.
- Project mode: up to 15 explicitly named source, test, documentation,
  ordinary configuration, or ordinary workflow files. Workflow changes require
  the separate owner sign-off above.

## Command delivery and retry behavior

Owner commands posted as PR conversation comments are validated by the same request parser as manual dispatch. The scheduled fallback polls only open PR conversation comments in this control repository; it does not inspect PR descriptions, review comments, or other repositories. Both paths produce the same normalized request outputs and feed the same patch allowlist, fixed offline test profile, PR publisher, and merge gate.

A valid comment is claimed before the agent execution job starts by a `github-actions[bot]` `rocket` reaction on the command comment. GitHub creates that reaction at most once per comment, so the fast path, the poller and any re-run that loses it skip execution. An audit comment records the claiming run and runner. If execution fails after the claim (including runner startup or quota failures), the command is not automatically replayed: inspect the failed run, correct the cause, then deliberately post a new owner command. The poller ignores already-claimed commands, commands older than two hours, and future-dated commands; it fails closed on API or pagination errors.

## Zero-cost constraints

- Use Cloudflare Workers Free; do not enable paid overage, prepaid credits or upgrades.
- Use GitHub-hosted `ubuntu-latest` for the standard Python CI workflow and as the agent default; Blacksmith is selected only by an explicit per-run owner choice.
- Blacksmith 2604 selection is enabled only because its dedicated probe passed: run 46938635638 ran on `blacksmith-2vcpu-ubuntu-2604-np4yidepjw2xmrse` (runner group `blacksmith scale sets - blacksmith-2vcpu-ubuntu-2604`). A Blacksmith 2404 job does not prove the 2604 label. The probe is manual-only to avoid recurring runner usage. If a future manual probe fails, set `BLACKSMITH_RUNNER_ENABLED: 'false'` so `blacksmith` requests fail closed.
- If free inference quota is exhausted, inference fails closed.
- This is on-demand, not an always-on server.

## 1. Cloudflare account and token

1. Sign in to Cloudflare dashboard and open Workers AI.
2. Select Use REST API, then Create a Workers AI API Token.
3. Copy the API token and account ID.
4. Keep both private. Never paste them into chat, issues, source files or logs.

Docs: https://developers.cloudflare.com/workers-ai/get-started/rest-api/
Model: https://developers.cloudflare.com/workers-ai/models/glm-4.7-flash/

## 2. GitHub fine-grained token

Create or update a fine-grained PAT with resource owner OpenFooty-Data-Engine,
repository access limited to exactly football-prediction-app and
OpenFooty-Data-Engine, and permissions:
- Contents: read/write
- Pull requests: read/write
- Actions: read-only
- Workflows: read/write (required to publish ordinary workflow-file changes)
- Metadata: required read-only default

Do not grant administration, Actions write, secrets, deployments or
organization permissions. The token is used only for private checkout, PR
publication, validated merging, and the owner-signoff gate. It is never passed
to the model. Until Workflows: read/write is enabled, ordinary workflow-file
changes cannot be published; all other supported project work remains usable.

## 3. GitHub Actions secrets

In football-prediction-app → Settings → Secrets and variables → Actions add:
- CLOUDFLARE_ACCOUNT_ID
- CLOUDFLARE_API_TOKEN
- GH_AGENT_TOKEN

Never commit or share secret values.

## 4. Trigger the agent

The workflow is Cloud AI Agent - bounded PR proposal. Start it manually from
Actions or post a command on a pull request as the repository owner. If GitHub
does not deliver an owner-authored `issue_comment` event, a five-minute
scheduled poller scans open PR issue conversations and submits one unprocessed
owner command through the same parser and validation pipeline. Every accepted
comment command (fast path or poller) is claimed with a
`github-actions[bot]` claim reaction before execution, so it runs at most once;
a failed run is not retried and must be re-posted. The poller ignores commands
older than two hours and reactions from any other account. Poll ticks use
their own concurrency group, so they never replace a pending manual dispatch
or comment run. Polling is restricted to owner-authored command comments in
this repository.

Test-only commands:

    /cloud-agent run app test_competition_candidate_engine_reconciliation.py
    /cloud-agent run engine tests/test_example.py

Existing commands use GitHub-hosted runners. To select a runner explicitly, use:

    /cloud-agent run app --runner blacksmith test_competition_candidate_engine_reconciliation.py
    /cloud-agent project app --runner github app.py,tests/test_app.py :: Implement the requested offline engineering change

The manual workflow dispatch also exposes a runner choice (`github` or
`blacksmith`). GitHub-hosted `ubuntu-latest` remains the default. Blacksmith
uses `blacksmith-2vcpu-ubuntu-2604`; the repository's existing test workflow
has independently demonstrated Blacksmith provisioning on its
`blacksmith-2vcpu-ubuntu-2404` pool. The `Cloud AI Agent - Blacksmith runner
probe` workflow boots that exact label with no secrets or token permissions
and fails unless the runner name matches it. Blacksmith selection is gated by
`BLACKSMITH_RUNNER_ENABLED` in the workflow; with it set to anything but
`'true'`, a `blacksmith` request is rejected with a setup error and never
falls back to GitHub-hosted runners.

Project-mode command syntax:

    /cloud-agent project app app.py,src/providers/example.py,tests/test_example.py,docs/architecture.md :: Implement the requested engineering change while preserving existing project invariants
    /cloud-agent project engine src/collector/source_catalogue.py,tests/test_source_catalogue.py,docs/architecture.md :: Add deterministic source catalogue validation

Use exact comma-separated paths. Project mode accepts up to 15 unique files.
The task is limited to 1,800 characters. The comment trigger accepts only the
exact repository owner account and only from a pull-request conversation.

## 5. Project invariants

- The repositories retain separate responsibilities and coordinated contracts.
- Owner authorization covers publicly accessible source data for project use;
  technical access controls, credentials, quotas, rate limits and provider
  restrictions remain respected.
- There is no artificial daily fixture-count cap: any count supported by valid
  source data and system capacity is allowed.
- Never fabricate or impute missing values or infer unverified fixture/team
  identities; do not silently promote unverified records to prediction-ready.
- Preserve TVD, prediction weights, recency weighting and provenance unless
  the owner explicitly changes those rules.
- Natural collection, fixture discovery, prediction and training are not run
  by this agent workflow. A task must not turn these on implicitly.


## NVIDIA and Gemini inference backups

The cloud agent uses the same bounded repository checkout, source context, exact
target-file allowlist, patch schema, and offline test gate for NVIDIA and Gemini
as it does for both Cloudflare accounts. Provider credentials are injected only
as GitHub Actions secrets and sent in authorization headers; they are never
included in model prompts or logs.

Configure these repository Actions secrets:

- `NVIDIA_API_KEY` — NVIDIA hosted inference API key.
- `GEMINI_API_KEY` — Google Gemini API key.

Optional repository Actions variables may override the model IDs:

- `NVIDIA_MODEL` (default: `meta/llama-3.3-70b-instruct`).
- `GEMINI_MODEL` (default: `gemini-2.5-flash`).

Fallback order is Cloudflare account 1 (GLM, then Gemma), Cloudflare account 2
(GLM, then Gemma), NVIDIA, then Gemini. A Cloudflare daily-quota response moves
to the next provider without waiting for the UTC reset. Each backup uses the
same complete repository/task context and strict output validation. No paid
overage or automatic billing is enabled by this integration.
