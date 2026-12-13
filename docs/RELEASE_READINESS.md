# Release readiness and controlled activation

## Current release decision

**Status: controlled production pilot implemented; activation remains blocked on owner configuration and live acceptance.**

The main branch now connects issue intake, a durable GitHub Contents ledger, repository reconnaissance, role-based provider routing, patch generation, credential-free isolated Docker execution, PR publication, exact-head evidence reconciliation, and automated health alerts. The coordinator workflow is gated and processes up to five task attempts sequentially per run, with a four-hour workflow timeout. The target dependency image and target-specific trusted test commands are prepared for the isolated sandbox target. The two football repositories are not in the active sandbox policy.

This is an integrated, tested pilot implementation, not proof of successful live provider execution or an activated autonomous service. Do not report agents as running or tasks as autonomously completed until the owner configures the trusted auditor and credentials, then the controlled end-to-end acceptance test below passes.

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

1. **Runtime orchestration:** `production_cycle.py` and the disabled-by-default `coordinator-cycle.yml` connect the durable ledger, review reconciliation, target reconnaissance, role-based provider routing, patch validation, isolated execution, PR publication, and review checkpoint settlement. Each internal cycle dispatches at most one task; one workflow run processes up to five cycles sequentially. Intake and coordinator workflows share one ledger concurrency group. The real provider/PR lifecycle still needs controlled live acceptance.
2. **Execution isolation:** `isolated_worker.py` now launches the patch executor in a disposable Docker container with no network, no credentials, a read-only root, bounded resources, and a writable checkout mount. A real Docker smoke test applies a patch and runs a trusted test successfully. The Docker host and image build remain part of the trusted runner boundary.
3. **Credential separation:** the central workflow token writes only the central ledger; a separate read token clones targets and reads PR evidence; a separate publisher token creates reviewable PRs; provider keys remain in the host coordinator. No host environment variables or credentials are passed into the isolated container.
4. **Trusted review identities:** configure the independent auditor allowlist in `OPENFOOTY_RUNTIME_POLICY_JSON`. A roster label or self-reported review is not an approval.
5. **Free-tier verification:** confirm exact provider, model, region, account entitlement, quota, and overage controls before enabling a provider. Keep maximum spend at USD 0. A configured key alone does not prove a free entitlement. If none is verified, the system must remain paused.
6. **Target repository policy:** the reviewed template `config/runtime_policy.example.json` now records the observed CI check names and trusted test commands for both approved target repositories. The isolated worker image preinstalls the dependency sets used by those projects' CI: the app's Python requirements and the data engine's pytest/Ruff tooling. The owner must replace the auditor placeholder, review the commands, and publish the JSON as `OPENFOOTY_RUNTIME_POLICY_JSON`. Test commands come only from this owner-controlled variable, never task text or model output. Keep existing project workflows enabled during migration.
7. **Operational monitoring:** `agent-health-monitor.yml` now checks the ledger every 30 minutes and creates/updates central GitHub issues for blocked tasks, exhausted retries and expired leases. It also opens an issue when the coordinator workflow fails (including ledger conflicts or provider/runtime errors). Task alerts close when the task is no longer in an alert state; a human-closed alert is treated as acknowledged and is not reopened automatically. Stale review checkpoints and repair-child lineage still need richer timestamps/monitoring.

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

Activation requires a deliberately harmless test task in the private `OpenFooty-Agent-Sandbox` repository. The evidence packet must include:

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

## Clock scope

All dispatch, lease, and cooldown timestamps use `datetime.now(timezone.utc)`.
`docs/SANDBOX_RUNTIME_AND_INTERNAL_CLOCK_AUDIT.md` is a historical audit of the
sandbox clock; it is not part of the dispatch path.

## Activation sequence

1. The production coordinator entrypoint and isolated Docker worker are now wired and covered by offline integration tests.
2. Configure the owner-controlled runtime policy, verify workflow permissions, and add the separate target read and publisher credentials.
3. Run the network-restricted offline acceptance workflow. It exercises the full control-plane lifecycle with fakes and separately builds and runs the real isolated Docker worker. It does not prove live provider entitlements or target-repository PR publication.
4. Configure only verified zero-cost provider credentials and confirm paid fallback/overage remains disabled.
5. Run the controlled live acceptance task through a real target repository, including provider response, sandbox attestation, PR publication, exact-head checks, trusted auditor review, and ledger settlement.
6. Set both `OPENFOOTY_PRODUCTION_DISPATCH_ENABLED=true` and `OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED=true` only after the live acceptance evidence is reviewed and the owner explicitly authorizes activation.

## Current safe operating mode

Until all blockers are closed:
- keep both `OPENFOOTY_PRODUCTION_DISPATCH_ENABLED` and `OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED` unset or false (the coordinator requires both to be exactly `true`);
- do not add provider keys or enable paid fallbacks before the consolidated setup step;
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

## Production coordinator workflow configuration

The coordinator workflow is present but remains disabled unless the repository
variables `OPENFOOTY_PRODUCTION_DISPATCH_ENABLED` and `OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED` are both exactly `true`. When
enabled, it checks the queue before building the worker image, then processes
up to five task attempts sequentially in a single run (maximum four hours).
This is a serialized pilot worker, not seven parallel agent processes. Before
enabling it, review `config/runtime_policy.json`, which defines the trusted
auditor and, for each target repository, required check names, trusted test
command argument arrays, and a command timeout.
Commands must be reviewed and must use only the executor's permitted
`python`, `python3`, or `pytest` executables.

The `OPENFOOTY_RUNTIME_POLICY_JSON` variable uses this shape (replace the
illustrative names/commands with values verified from each target repository):

```json
{
  "auditor_logins": ["trusted-auditor-login"],
  "execution_targets": ["OpenFooty-Data-Engine/football-prediction-app"],
  "repositories": {
    "OpenFooty-Data-Engine/football-prediction-app": {
      "required_checks": ["unit-tests"],
      "trusted_test_commands": [["python", "-m", "pytest", "-q"]],
      "command_timeout_seconds": 300,
      "owner_signoff_required": false,
      "owner_logins": [],
      "allowed_paths": ["tests/test_example.py"]
    }
  }
}
```

`execution_targets` is the owner-controlled list of repositories that may run
tasks. A policy that names more than one repository must set it explicitly;
otherwise dispatch fails closed. `allowed_paths` is an optional exact-file
allowlist per repository; omitting it keeps the reviewed built-in profile for a
known repository. A new organization repository has no built-in profile, so its
policy must set `allowed_paths` or execution fails closed.

Only include a target after its real required check names and trusted test
commands have been confirmed. The example command is illustrative, not an
assertion about the paused football repositories. Additional packages imported
by target tests are not automatically installed from target requirements; they
must be included in a reviewed worker dependency image/bundle without exposing
provider or publisher credentials. Set owner sign-off to true
with an explicit owner login allowlist when the task touches a path that
requires it.

The workflow expects separate secrets named
`TARGET_REPOSITORY_READ_TOKEN` and
`TARGET_REPOSITORY_PUBLISHER_TOKEN`; the former needs target Contents read,
while the latter needs target Contents read/write and Pull requests read/write.
They must not be the same credential. The central Actions `GITHUB_TOKEN`
needs Contents write only for the central ledger. Provider secrets and
zero-cost confirmation are configured separately after entitlement checks.
No secret value belongs in this repository or in task/model context.

## Agent health alerts

The monitor needs central `GITHUB_TOKEN` permissions `contents: read` and
`issues: write`. It does not require target repository tokens or model API
keys. Alert issues use the `[Agent Alert]` title prefix, so they are not
accepted by the task-intake workflow, which only accepts `[Agent Task]`.

## Actions-minute protection

To avoid paying for two scheduled runners every 30 minutes, the health monitor's
scheduled job runs only while production dispatch is disabled. Once
both dispatch variables are `true`, task-alert synchronization runs
inside the coordinator job instead. The separate monitor workflow remains
available for manual runs and failed/timed-out/cancelled coordinator workflow
alerts. The coordinator job has `issues: write` only for central alert issues;
that token is never passed to the isolated worker.

## Target runtime preparation completed

The current target CI configurations were inspected read-only. The policy
template records these exact check names and commands:

- `OpenFooty-Data-Engine/football-prediction-app`: required check
  `Python 3.11 checks`; compileall, unittest discovery, and the existing
  deployment smoke check.
- `OpenFooty-Data-Engine/OpenFooty-Data-Engine`: required check `test`;
  pytest and Ruff.

The disposable worker image installs the dependencies required by these
commands before the container starts. Patch execution still runs with
`--network none`; no package installation occurs inside the worker. The
policy template is illustrative until the owner replaces the auditor login
placeholder and installs it as the repository Actions variable.

A coordinator queue-precheck output escaping defect was also corrected so
GitHub Actions receives actual newline-delimited `GITHUB_OUTPUT` values and
can conditionally build the executor image when work is queued.
