# Independent sandbox orchestration: Cloudflare and Gemini audit

**Status:** research and architecture decision; no deployment, credentials, scheduled workflows, or production-dispatch flags changed.

**Execution scope:** exactly `OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox`. The control-plane repository remains the home of trusted orchestration code and the durable ledger; it is not an execution target.

## Decision

A zero-cost, API-driven JavaScript orchestration layer is technically feasible on Cloudflare Workers/Workflows. It can remove the Python coordinator and Docker host from the *control-plane path* if the coordinator is carefully ported and tested. It cannot run the existing Docker executor on Cloudflare's Free plan.

The most promising design is:

1. Keep the current Cloudflare Cron Trigger and SQLite Durable Object as the single clock and idempotency/lease authority during the first migration stage.
2. Replace the external `CLOCK_EXECUTOR_URL` dependency with a Cloudflare Workflow binding. The Durable Object creates one deterministic Workflow instance for a claimed tick. The workflow instance then persists its own steps, retries, sleeps, and progress.
3. Port only the bounded sandbox coordinator operations to JavaScript/TypeScript: read the central task ledger, enforce exact sandbox-only policy, retrieve the approved sandbox source, call the model, validate a strictly scoped proposal, and publish a PR using a separated publisher credential.
4. Use the sandbox repository's ordinary, unprivileged GitHub pull-request CI as the trusted test runner. The CI must run on the exact PR head, receive no publisher, merge, auditor, or provider secrets, and report the required test/check statuses.
5. Keep independent review and exact-head merge authorization as separate gates. A model or Worker must never approve its own PR or bypass the reviewer/merge identity controls.

This is a staged migration, not a claim that the existing Python coordinator has already been replaced.

## What the current code proves

The current Python coordinator is not a thin model wrapper. `production_cycle.py` owns repository checkout, provider routing, ledger claims, reconnaissance, patch proposal validation, isolated execution, PR publication, completion evidence, and review settlement.

The existing executor deliberately:
- prepares the proposed patch on the trusted host;
- tests a read-only checkout inside a disposable Docker container;
- disables container networking and forwards no host credentials;
- checks the worker's attestation against the prepared base SHA, patch digest, changed paths, and resulting tree.

That is a meaningful security boundary. Removing Docker without replacing its assurance would be a regression.

The current `clock/worker.js` only sends a fixed signed payload to an external HTTPS executor in dispatch mode. It does not run the Python coordinator, and no executor URL is configured. The clock remains shadow-only and undeployed.

## Cloudflare capability and cost findings

Official Cloudflare documentation checked on 11 December 2026:

- Workers Free: 100,000 requests/day, 10 ms CPU per invocation, 50 external subrequests per invocation, five Cron Triggers per account, and a 15-minute maximum wall time for a Cron invocation. Network wait time does not count as CPU time. [Workers limits](https://developers.cloudflare.com/workers/platform/limits/)
- Cron Triggers run on UTC and invoke a Worker's `scheduled()` handler. [Cron Triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/)
- Workflows are included on Free. Free limits include 3,000 steps/day, 10 ms CPU per step, 100,000 executions/day shared with Workers, 100 concurrent running instances per account, 1 MiB non-stream step results, and three-day retention for completed state/logs. Sleeps do not count toward the per-workflow step limit. [Workflow limits](https://developers.cloudflare.com/workflows/reference/limits/) · [Workflow pricing](https://developers.cloudflare.com/workflows/reference/pricing/)
- Workflows support durable steps, retries, and sleeps while waiting on APIs or timers. Each step should be small and idempotent. [Workflow guide](https://developers.cloudflare.com/workflows/get-started/guide/) · [Workflow rules](https://developers.cloudflare.com/workflows/build/rules-of-workflows/)
- A Worker can create a Workflow instance with a caller-supplied ID. Duplicate IDs are rejected while the previous instance remains retained; the caller must handle the already-exists case idempotently. [Workers Workflow API](https://developers.cloudflare.com/workflows/build/workers-api/)
- Cloudflare Containers are explicitly available on the Workers Paid plan, not Free. The published base Workers Paid plan is USD 5/month before any additional container usage. [Containers overview](https://developers.cloudflare.com/containers/) · [Containers pricing](https://developers.cloudflare.com/containers/platform/pricing/)

### Consequence

Do not try to squeeze the current Docker executor into a Free Worker. Use Workers for small API operations and Workflows for durable orchestration. Use GitHub's existing sandbox CI to execute the trusted tests, provided its PR workflow is confirmed to be unprivileged and exact-head.

The five-minute clock fires 288 times/day. Do not create a Workflow instance for every empty tick. The clock should first perform a bounded queue/review preflight and create an instance only when actual sandbox work is due. This keeps Workflow step use proportional to real work rather than clock frequency. The 3,000-step/day allowance is a hard operational budget, not an unlimited background-agent allowance.

A Cloudflare Cron Trigger still invokes the Worker scheduled handler on every configured tick. An “empty tick” means that the handler ran and its bounded preflight found no eligible task; it does not mean Cloudflare skipped the invocation or its request/CPU usage. The GitHub pull-request/push test workflow runs CI only and does not invoke the Cloudflare scheduled handler or production dispatcher.

## Gemini Live: supported role

The model-specific Google documentation for `gemini-3.8-live` lists function calling as supported, but structured output and code execution as unsupported. The generic Live API supports bidirectional sessions and tool/function-call messages; the model-specific capability table must take precedence when deciding which tools a particular model supports.

- [Gemini 3.8 Live model capabilities](https://docs.cloud.google.com/gemini/platform/models/gemini/3-8-live)
- [Gemini Live API reference](https://docs.cloud.google.com/gemini-enterprise-agent-platform/reference/models/live-api)

Therefore:
- Gemini Live can be used for bounded planning, task clarification, and calling a small, fixed set of Worker-owned tools.
- It is not a durable scheduler, a repository host, a Docker runner, or a substitute for trusted tests.
- Do not assume that `gemini-3.8-live` can use Gemini's separate code-execution tool. Its model-specific page says that tool is unsupported.
- Keep the existing standard Gemini text-model route for strict code-patch generation and JSON-schema-constrained responses. The current `live_api.py` adapter is text-only; it does not yet implement function-call handling. Any Live tool-calling integration is a separate, testable change.
- Continue to enforce the owner-maintained free-model allowlist, project-specific zero-cost confirmation, quota cooldowns, and no-paid-fallback policy. A public free-tier listing is not proof that this particular project has free quota.

A Live session is a bounded interaction, not a continuously running agent. The durable Workflow must own task state, retries, and progress across model sessions.

## Proposed task lifecycle

1. **Clock claim:** Durable Object claims one UTC slot and creates a deterministic, sandbox-scoped Workflow instance. If instance creation reports an existing ID, confirm the existing instance before treating it as accepted; never blindly create a second task.
2. **Ledger preflight:** Workflow reads the central GitHub Contents ledger, verifies schema and compare-and-swap revision, and selects only eligible sandbox tasks. It must leave out-of-scope records untouched.
3. **Reconnaissance:** Workflow reads the sandbox repository's exact base commit, approved instructions, relevant source, and required CI definitions. No project code is executed in the orchestration Worker.
4. **Model step:** Use Gemini Live only for bounded function-calling/planning where useful. Use the approved text-model route for code proposals requiring structured JSON. Model output is untrusted data.
5. **Patch gate:** Enforce the hard-coded repository and path allowlist, size limits, non-empty change, exact base SHA, and expected file set before any GitHub write. Never accept repository names, write destinations, commands, or credentials from model output.
6. **PR publication:** Use a target-repository publisher credential stored as a Cloudflare secret. It may create a branch and PR only; it must not have merge authority. The Worker itself must never expose that credential to the model.
7. **Test gate:** The sandbox PR workflow runs trusted tests on the exact PR head with no secrets. The Workflow polls checks with durable sleeps or receives a verified GitHub webhook. It must verify that the tested SHA is still the current PR head.
8. **Independent review:** Wait for the configured independent auditor identity to approve the exact same head. A stale approval or changed head invalidates the checkpoint.
9. **Merge gate:** Keep merge authority separate from the model and publisher. Reuse the existing guarded merge/evidence contract only after a parity implementation and adversarial tests exist. Do not auto-merge based solely on green CI.
10. **Settlement:** Update the central ledger using compare-and-swap; preserve failed attempts and audit evidence. Retry only transient failures, with bounded backoff and identity-specific GitHub cooldowns.

## Security and parity requirements before implementation

The JavaScript port must not be considered ready until tests prove all of the following:

- The only permitted target is the exact sandbox repository; policy overrides that add any repository are rejected.
- The only permitted changed path is the current sandbox-approved path. The path is selected by trusted policy, never by model output.
- Task claims, leases, idempotency, retries, quota cooldowns, and ledger compare-and-swap preserve current semantics.
- No model output is interpreted as a shell command, executable script, repository locator, token, or arbitrary API URL.
- The Worker does not run model-generated code or project code.
- The PR CI test job receives no secrets and cannot publish, merge, or alter the central ledger.
- Tests and independent review are bound to the exact current PR head SHA and tree.
- Publisher and merger identities remain distinct; the model cannot approve or merge.
- A failure at every step is recoverable without duplicate PRs, lost ledger state, consumed attempts for quota deferrals, or widening scope.
- Workflow step consumption is measured against the 3,000/day Free quota under realistic retries and review delays.
- No paid Cloudflare feature, overage, automatic upgrade, or paid model fallback is enabled.

## Staged implementation plan

**Stage A — parity inventory (no workflow changes):** map every externally visible operation and state transition in `production_cycle.py`, its called modules, and the ledger schema. Identify which operations can be pure JavaScript/API calls and which currently rely on local Git/Docker. Build golden fixtures from existing tests.

**Stage B — isolated JavaScript coordinator prototype:** implement only sandbox queue preflight, fixed-path source retrieval, model request adapter, patch validation, branch/PR publication, and exact-head CI polling. Use fake GitHub/Gemini clients in tests. Do not add production secrets or dispatch flags.

**Stage C — Workflow durability:** connect the clock Durable Object to a Workflow binding with deterministic IDs, explicit duplicate-instance handling, small idempotent steps, bounded retries, and durable sleeps. Keep the external executor disabled until the workflow is proven in shadow mode.

**Stage D — CI-as-test-runner proof:** inspect the sandbox repository's PR workflow for secret exposure, trigger conditions, trusted test commands, and exact-head reporting. Run an intentionally harmless test PR in a controlled branch and verify that the Workflow reads the result without executing target code itself.

**Stage E — independent review and merge parity:** port or reuse the evidence contract only after tests show exact SHA, exact tree, reviewer identity, and merge authorization are preserved. Keep manual merge authority until the independent path passes.

**Stage F — owner-authorized cutover:** only after all stages pass, deploy the Worker/Workflow, configure least-privilege secrets, implement an observable shadow-run registry (tick ID, expected/observed execution, drift and duplicate suppression), shadow-compare the clock, and request explicit owner authorization to activate. The shadow registry and comparison instrumentation do not exist yet; this is a future acceptance requirement, not a current capability. Do not modify the existing scheduled workflows before that authorization.

## Stage C0 — Worker-to-ledger shadow read

The first integration slice now exists on the `clock-worker-ledger-shadow` branch:

- In `CLOCK_MODE=shadow`, the Durable Object can optionally read the central task ledger using `CLOCK_LEDGER_READ_TOKEN`.
- The token is intended to be a dedicated, least-privilege **Contents: read-only** credential. It is not the Python ledger writer, publisher, auditor, or merge credential.
- The JavaScript ledger adapter has an explicit `readOnly` mode. Its `save()` method rejects before any network request.
- The observer validates the complete ledger snapshot, applies the fixed sandbox task/path policy, and records a read-only readiness snapshot. It does not claim tasks, renew leases, increment attempts, write to the GitHub ledger, or call an executor.
- The public health response exposes aggregate counts and status only; selected task IDs remain in Durable Object storage and are not returned by the health endpoint.
- If the read token is absent, the observation is `not_configured`; API or schema failures are recorded as fixed error codes. No failure falls through to dispatch.
- CI covers the observer and the adapter's no-write guarantee. This branch is not merged or deployed, and no Cloudflare secret has been configured.

This is deliberately **not** the Workflow binding. It proves that the clock can observe the durable task ledger without becoming a writer or executor. The next step is to test the Worker-to-ledger read in a controlled shadow environment, then design Workflow instance IDs, duplicate handling, idempotent steps, and durable retry/sleep semantics separately.

## Current conclusion

- **Feasible at $0:** durable clock, API orchestration, model calls within verified free quotas, GitHub PR creation, and durable polling/retries, subject to published Cloudflare/Gemini/GitHub quotas.
- **Not feasible on Cloudflare Free alone:** running the existing Docker-based isolated test executor.
- **Viable alternative:** let GitHub PR CI run the sandbox's trusted tests while Cloudflare orchestrates the lifecycle, after proving CI isolation and exact-head evidence. This still uses GitHub Actions for test execution, but removes GitHub Actions as the scheduler/coordinator.
- **Implemented and merged:** JavaScript version-1 durable task ledger/CAS adapter, sandbox policy/scheduler, patch-proposal manifest binding, and concurrency/recovery tests (PR #386). The adapter is now imported by the Worker only on the separate, unmerged shadow-read branch described above.
- **Not yet implemented:** Cloudflare Workflow binding, Live function-call adapter, Cloudflare deployment, configured secrets, production shadow-run comparison registry, and end-to-end acceptance. Worker-to-ledger shadow reading exists only as an unmerged prototype.
- **No production settings changed:** existing scheduled workflows and dispatch flags were not touched; the deferred scheduled run was not inspected.


## Verified sandbox CI candidate

Read-only inspection of `OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox` on 11 December 2026 confirmed:

- The sandbox repository is public. GitHub-hosted standard runners are free for public repositories; therefore this particular test runner does not consume the private-repository monthly minutes allowance. [GitHub Actions billing](https://docs.github.com/en/actions/concepts/billing-and-usage)
- `.github/workflows/sandbox-tests.yml` runs on both pushes to `main` and pull requests targeting `main`.
- The workflow grants only `contents: read`, checks out with `persist-credentials: false`, sets up Python 3.12, and runs `python -m unittest discover -s tests -v` with a five-minute job timeout.
- The workflow declares no secrets and no publishing, issue-writing, or merge permissions.

This is a strong fit for the proposed test-runner role. It is still a check result, not the full attestation currently produced by the Docker executor. The future coordinator must independently verify the exact current PR head SHA, inspect the complete changed-path set and Git tree, and read the required check conclusion for that same SHA before accepting the test gate. The model/publisher must never be able to alter the trusted workflow or its path policy.

**Hardening before production reliance:** the sandbox workflow currently references `actions/checkout@v4` and `actions/setup-python@v5` by mutable version tags. Pin both to reviewed immutable commit SHAs, and review the pinned action source, before treating the workflow as a production trust boundary. This research did not modify the sandbox repository or its workflow.

## Follow-up hardening and prototype status

- The sandbox CI action references were pinned to the resolved immutable upstream commit SHAs in a separate sandbox PR: [OpenFooty-Agent-Sandbox PR #4](https://github.com/OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox/pull/4). Its `sandbox-tests` job passed on head `b5f664432fc05caf8b1771341cfdd2aa845ecadc`; the PR remains open pending review/merge.
- The control-plane prototype now contains pure JavaScript policy/evidence and sandbox scheduler modules under `clock/coordinator/`. PR #386 merged these into `main`. The new shadow observer reads a supplied ledger snapshot but does not call Gemini or execute tasks.
- The prototype deliberately hard-codes the sandbox repository and the one allowed test path. The scheduler port does not yet implement the durable ledger, claim persistence, repository reads, patch application, PR publication, review, merge, or provider quota governor.
- The Worker-to-ledger integration remains an isolated prototype on `clock-worker-ledger-shadow`. It is not deployed and has no configured ledger secret, Workflow binding, or production dispatch capability.
