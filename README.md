# OpenFooty Autonomous Agents

Central control plane and shared runtime for autonomous agents serving the OpenFooty projects.

## Scope

This repository owns reusable agent infrastructure:
- task intake, prioritisation, deduplication and bounded task dispatch;
- mandatory, safe repository reconnaissance before any task is claimed;
- provider/model adapters, quota-aware routing and retry classification;
- engineering, independent-auditor, evidence-review and recovery role contracts;
- immutable handoff/evidence schemas and validation utilities;
- health monitoring, progress reporting and operational runbooks;
- reusable GitHub Actions workflows and integration clients.

The project repositories remain the source of truth for football-domain code, data, tests and deployment:
- `OpenFooty-Data-Engine/football-prediction-app`
- `OpenFooty-Data-Engine/OpenFooty-Data-Engine`

## Mandatory pre-task reconnaissance

Every agent must scan the exact target repository and commit before claiming or editing work. The scanner inventories project structure, safe instructions, manifests, tests, workflows, recent commits and working-tree status without executing project code or reading secret contents. Agents must inspect relevant source files after reading the scan report.

Run:

```bash
python -m openfooty_agents.recon.scanner /path/to/checked-out/repository --output artifacts/repository-reconnaissance.json
```

Attach the resulting SHA-256 `scan_id` to the queued task using `attach_reconnaissance(task, scan_id)`. The durable ledger rejects a RUNNING task without this evidence. Repeat the scan if the target commit changes before work begins.

See [Mandatory repository reconnaissance](docs/REPOSITORY_RECONNAISSANCE.md) for the required agent report and safety boundaries.

## Execution and draft PR publishing

Model-generated patches are proposals only. The guarded executor requires a
caller-provisioned isolated checkout, applies allowlisted patches, runs trusted
checks and binds the result to an exact base SHA, patch digest and Git tree.
A separate publisher can create a draft PR only when its reconstructed Git tree
matches that tested result. The publisher token must never enter the model or
test process. No role can merge or self-approve. See
[Publisher boundary](docs/PUBLISHER_BOUNDARY.md).

This code is not a production isolated runner or live dispatcher by itself.
Automatic dispatch remains disabled until the restricted runner, narrowly
scoped publisher credentials, exact-head required-check monitor and completion
gate are integrated and exercised end-to-end.

## Migration safety

Migration is staged. Existing project workflows remain enabled until their central replacements have been integrated and validated in each project repository. Do not delete or disable an existing workflow merely because a copy exists here.

Never move API keys, tokens, private keys, environment files, or other secret values into this repository. Keep credentials in the relevant GitHub Actions or provider secret store. Documentation may list secret *names* only.

All agent changes must use small, reviewable pull requests. Agents may propose code and evidence; they must not grant themselves owner authority, bypass required checks, or approve their own work.

## Initial structure

- `openfooty_agents/contracts/`: shared role and handoff policy.
- `openfooty_agents/coordinator/`: task scheduling, reconnaissance gate and recovery.
- `openfooty_agents/recon/`: bounded read-only repository scanner.
- `openfooty_agents/providers/`: model/provider adapters and routing.
- `openfooty_agents/integrations/`: thin clients for the two project repositories.
- `openfooty_agents/monitoring/`: health, quota and progress reporting.
- `workflows/`: reusable GitHub Actions workflows.
- `tests/`: isolated tests for shared agent infrastructure.
- `docs/migration/`: source inventory, migration map and cutover checklist.

See [Migration plan](docs/migration/PLAN.md) for the staged transfer.
