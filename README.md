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

Attach the resulting SHA-256 `scan_id` to the queued task using `attach_reconnaissance(task, scan_id, base_sha)`. The durable ledger rejects a RUNNING task without this evidence. Repeat the scan if the target commit changes before work begins.

See [Mandatory repository reconnaissance](docs/REPOSITORY_RECONNAISSANCE.md) for the required agent report and safety boundaries. Submit fresh work through the [task intake CLI](docs/TASK_INTAKE.md), which validates and queues tasks without starting agents.

## Completion is evidence-gated

The dispatcher does not accept a success boolean or agent narrative as proof.
It requires an exact-head PR evidence packet: tested and published Git trees
must match, every required check must pass on the same PR head, and an
independent auditor must approve that exact SHA. Draft PRs, stale evidence and
missing required owner sign-off block completion. See
`openfooty_agents.coordinator.completion`.

## AI data completion

The `data_completion` seat investigates incomplete football records with grounded
Gemini text models and writes evidence-linked candidates only. The scheduled
batch uses `generateContent` with Google Search grounding; Gemini Live is an
operator-only, on-demand comparison route and is never scheduled. The completion
worker holds no git or publisher credentials and cannot write canonical data.
See [Data completion specialist](docs/COMPLETION_SPECIALIST.md) and
[Gemini model routing](docs/GEMINI_MODEL_ROUTING.md).

## Release readiness

The current codebase is an integrated foundation, not an activated autonomous service. Production dispatch remains disabled until the isolated execution, separated publisher, orchestration, trusted review identities, and controlled end-to-end acceptance test are complete. See [Release readiness and controlled activation](docs/RELEASE_READINESS.md) for the exact blockers and acceptance criteria.\n\n## Migration safety

Migration is staged. Existing project workflows remain enabled until their central replacements have been integrated and validated in each project repository. Do not delete or disable an existing workflow merely because a copy exists here.

Never move API keys, tokens, private keys, environment files, or other secret values into this repository. Keep credentials in the relevant GitHub Actions or provider secret store. Documentation may list secret *names* only.

All agent changes must use small, reviewable pull requests. Agents may propose code and evidence; they must not grant themselves owner authority, bypass required checks, or approve their own work.

## Initial structure

- `openfooty_agents/contracts/`: shared role and handoff policy.
- `openfooty_agents/coordinator/`: task scheduling, reconnaissance gate, recovery, and health monitoring.
- `openfooty_agents/recon/`: bounded read-only repository scanner.
- `openfooty_agents/providers/`: model/provider adapters, routing, cooldowns, and cost reporting.
- `openfooty_agents/policies/`: repository access and merge policy.
- `openfooty_agents/execution/`: bounded patch execution and verification.
- `openfooty_agents/integrations/`: thin clients for the two project repositories.
- `openfooty_agents/recovery/`: lease and crash-recovery helpers.
- `.github/workflows/`: GitHub Actions workflows.
- `tests/`: isolated tests for shared agent infrastructure.
- `docs/migration/`: source inventory, migration map and cutover checklist.

See [Migration plan](docs/migration/PLAN.md) for the staged transfer.
