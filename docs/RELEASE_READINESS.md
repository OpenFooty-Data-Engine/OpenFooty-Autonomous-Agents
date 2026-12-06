# Release readiness and controlled activation

## Current release decision

**Status: integration foundation merged; autonomous production activation is blocked.**

The main branch contains the dispatcher, durable ledger interfaces, lease heartbeat, provider adapters, patch validation, guarded patch execution, PR publisher, bounded repair planner, and exact-head GitHub evidence reader. The repository's unit-test workflow and provider preflight workflow are present.

These components are policy/runtime building blocks, not a deployed service. In particular, no production workflow currently connects task intake to provider execution, isolated patch execution, publication, independent review, and final ledger settlement. Do not report agents as running or tasks as autonomously completed until the controlled end-to-end acceptance test below passes.

## Seven defined agent seats

The seven seats are defined in `config/agent_roster.json`:
1. Main Coordinator and Task Dispatcher
2. Engineering and Coding
3. Independent Evidence Review
4. Testing and Failure Recovery
5. End-to-End Readiness
6. Data Collection and Validation
7. Research and Documentation

A roster entry is a role definition and routing preference, not proof that an agent process is provisioned, has a valid free provider entitlement, or is currently working. The role contract now defines explicit least-privilege policy classes for all seven seats plus the separate auditor identity. These are policy primitives: production orchestration must still enforce them at every tool boundary and use isolated credentials; do not infer that a role label alone enforces access.

## Mandatory blockers before live activation

1. **Runtime orchestration:** the deterministic `run_cycle` coordinator primitive is implemented and tested; still implement a production entrypoint/workflow that connects task intake, queue/ledger, reconnaissance, provider routing, proposal validation, isolated execution, publication, exact-head evidence collection, and settlement. Serialize ledger writers and preserve lease/heartbeat behavior.
2. **Execution isolation:** provision disposable execution workers with no provider keys, project secrets, or GitHub write credentials. Enforce restricted network egress outside the Python patch guard. The current `sandbox.py` is not an OS/container sandbox.
3. **Credential separation:** use separate narrowly scoped credentials for read-only evidence collection, private ledger access, and PR publication. Never expose publisher or ledger write credentials to model or test execution processes.
4. **Trusted review identities:** configure the independent auditor allowlist and any required owner identity in protected policy. A roster label or self-reported review is not an approval.
5. **Free-tier verification:** confirm exact provider, model, region, account entitlement, quota, and overage controls before enabling a provider. Keep maximum spend at USD 0. A configured key alone does not prove a free entitlement. If none is verified, the system must remain paused.
6. **Target repository policy:** verify approved repository allowlists, branch protections, required checks, GitHub App permissions, and secret environments in each target repository. Keep existing project workflows enabled during migration.
7. **Operational monitoring:** add alerts for expired leases, ledger conflicts, quota pauses, failed repair children, stale PR evidence, and stalled tasks. Human escalation must be available.

## Offline lifecycle integration coverage

The network-restricted test suite now includes
`tests/test_controlled_offline_lifecycle.py`. It exercises one complete
control-plane lifecycle using deterministic fakes: strict task intake, fresh
commit-bound reconnaissance, one-task dispatch, a durable awaiting-review
checkpoint, and final settlement only after required checks and an independent
auditor approval match the exact PR head. It also asserts that a published PR
is not regenerated while review is pending.

This is stronger integration coverage than isolated unit tests, but it does
not prove provider connectivity, real GitHub publication, trusted identity
configuration, or OS-level worker isolation. Those remain mandatory production
activation gates below.

## Controlled end-to-end acceptance test

Activation requires a deliberately harmless test task in a disposable test repository or dedicated test branch. The evidence packet must include:

- a task accepted and durably queued;
- a reconnaissance scan bound to the exact base commit;
- a provider response using a verified zero-cost entitlement, or a deterministic offline test executor for the first infrastructure-only test;
- a patch constrained to the task's allowlist;
- execution on an ephemeral isolated worker with no write credentials;
- trusted tests passing and an attestation binding base SHA, patch digest, changed paths, and resulting tree;
- a separate publisher creating a PR only after validating that attestation;
- required checks passing on the exact current PR head;
- an independent auditor approving that same head;
- the coordinator reading evidence from GitHub and settling the ledger only after every gate passes;
- a forced failure demonstrating bounded recovery, no recursive repair, and no paid fallback;
- proof that no secret appears in logs, artifacts, model context, or the execution environment.

Capture run URLs, commit SHAs, PR URL, check names, review identity, ledger state transitions, and the final cost report. A green unit-test suite is necessary but does not substitute for this test.

## Activation sequence

1. Finish the orchestration and isolation implementation.
2. Validate all workflow permissions and protected environments.
3. Run the network-restricted offline acceptance workflow with a fake executor and mocked provider/GitHub boundaries. This workflow uses a disposable Docker container with no runtime network, no secrets, no write token, a read-only root filesystem and bounded resources. It validates the offline integration path, not production provider dispatch or a cloud-hosted multi-tenant sandbox.
4. Configure only verified zero-cost provider credentials and protected GitHub credentials.
5. Run the controlled live acceptance task.
6. Enable scheduled or recurring dispatch only after the acceptance evidence is reviewed and the owner explicitly authorizes activation.

## Current safe operating mode

Until all blockers are closed:
- keep production dispatch disabled;
- do not add provider keys or enable paid fallbacks;
- do not claim background agents are active;
- continue unit tests, static audits, network-restricted offline simulations, and documentation;
- preserve manual PR review and owner-controlled merge authority;
- do not modify the football application or data-engine repositories while their work is paused.

This is a deliberate safety boundary, not a claim that the autonomous system is fully assembled.


## Gemini Live model policy

The Gemini Developer API pricing page lists Gemini 4 Live, Gemini 3.8
Live, and Gemini 3.8 Live Extended Thinking as free of charge on the Standard
free tier. For Gemini 4 Live, Google's current free-tier rate-limit table lists
65,000 tokens per minute and does not set fixed RPM or daily-request limits.
That is a high-allowance route, not unlimited token throughput or guaranteed
capacity. Model availability and actual capacity can vary by project.

The router enables `gemini-4-live`, `gemini-3.8-live`, and
`gemini-3.8-live-extended-thinking` only through the dedicated Gemini Live API
adapter. They are not sent to generateContent and are not used as code-
generation fallbacks. The owner-maintained `GEMINI_FREE_MODELS` allowlist and
`GEMINI_ZERO_COST_CONFIRMED=true` remain mandatory. Quota exhaustion pauses
the selected model; paid overages, paid fallback, and automatic upgrades remain
disabled.

Official references:
- Gemini Developer API pricing: https://ai.google.dev/gemini-api/docs/pricing/
- Gemini API rate limits: https://ai.google.dev/gemini-api/docs/rate-limits
