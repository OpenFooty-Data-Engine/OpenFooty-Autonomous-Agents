# OpenFooty Autonomous Agents

Central control plane and shared runtime for autonomous agents serving the OpenFooty projects.

## Scope

This repository owns reusable agent infrastructure:
- task intake, prioritisation, deduplication and bounded task dispatch;
- provider/model adapters, quota-aware routing and retry classification;
- engineering, independent-auditor, evidence-review and recovery role contracts;
- immutable handoff/evidence schemas and validation utilities;
- health monitoring, progress reporting and operational runbooks;
- reusable GitHub Actions workflows and integration clients.

The project repositories remain the source of truth for football-domain code, data, tests and deployment:
- `OpenFooty-Data-Engine/football-prediction-app`
- `OpenFooty-Data-Engine/OpenFooty-Data-Engine`

## Migration safety

Migration is staged. Existing project workflows remain enabled until their central replacements have been integrated and validated in each project repository. Do not delete or disable an existing workflow merely because a copy exists here.

Never move API keys, tokens, private keys, environment files, or other secret values into this repository. Keep credentials in the relevant GitHub Actions or provider secret store. Documentation may list secret *names* only.

All agent changes must use small, reviewable pull requests. Agents may propose code and evidence; they must not grant themselves owner authority, bypass required checks, or approve their own work.

## Initial structure

- `openfooty_agents/contracts/`: shared role and handoff policy.
- `openfooty_agents/coordinator/`: task scheduling and recovery.
- `openfooty_agents/providers/`: model/provider adapters and routing.
- `openfooty_agents/integrations/`: thin clients for the two project repositories.
- `openfooty_agents/monitoring/`: health, quota and progress reporting.
- `workflows/`: reusable GitHub Actions workflows.
- `tests/`: isolated tests for shared agent infrastructure.
- `docs/migration/`: source inventory, migration map and cutover checklist.

See [Migration plan](docs/migration/PLAN.md) for the staged transfer.
