# Autonomous-agent migration plan

## Objective
Move reusable autonomous-agent code and operations out of the two football repositories into this private control-plane repository, then leave small project-specific integration points in each source repository.

## Confirmed source inventory

### football-prediction-app
Agent-related workflows/configuration identified:
- `.github/workflows/agent-eligible-auto-merge.yml`
- `.github/workflows/agent-evidence-review.yml`
- `.github/workflows/agent-independent-auditor.yml`
- `.github/workflows/agent-lineup-qa.yml`
- `.github/workflows/autonomous-development.yml`
- `.github/workflows/cloud-agent-auto-retry.yml`
- `.github/workflows/cloud-agent-owner-signoff.yml`
- `.github/workflows/cloud-ai-agent-connectivity.yml`
- `.github/workflows/cloud-ai-agent-pr-only.yml`
- `.github/workflows/cloud-ai-agent-readonly.yml`
- `.github/workflows/cloud-ai-agent-runner-probe.yml`
- `.github/workflows/prediction-readiness-agent.yml`
- `.github/codex/autonomous-development-prompt.md`
- `.github/codex/autonomous-output-schema.json`
- `scripts/agent_roles/`, `scripts/cloud_agent/`
- agent role contract and evidence-review tests
- `docs/agents/` specifications and agent operations/verification reports

The app also contains domain-specific readiness logic and provider/data code. Those remain in the app; the central runtime will call them through a narrow integration interface.

### OpenFooty-Data-Engine
Agent-related workflows/code identified:
- `.github/workflows/agent-eligible-auto-merge.yml`
- `.github/workflows/agent-evidence-review.yml`
- `.github/workflows/agent-independent-auditor.yml`
- `scripts/agent_roles/`
- `scripts/cloud_agent/role_contract.py`
- `test_cloud_agent_role_contract.py`

The engine's provider collection, fixture reconciliation, catalogue and football data pipelines are not agent infrastructure and remain in the engine.

## Target ownership

| Capability | Central repository | Project repository |
|---|---|---|
| Role permissions and immutable handoffs | Owns shared implementation | Imports or pins shared version |
| Task queue, deduplication and prioritisation | Owns | Supplies bounded tasks |
| Model/provider routing and quota-aware retries | Owns | Supplies allowed task context |
| Generic engineering/auditor/evidence workflows | Owns reusable workflow templates | Thin caller workflows |
| Prediction-readiness acceptance criteria | Shared runner only | App owns domain-specific checks |
| Fixture/data validation logic | Agent orchestration only | Engine/app own validation code |
| Project tests and deployment | No | Owns |

## Phases
1. Inventory and contract extraction — preserve current behaviour, identify shared versus domain-specific code, and add regression tests here.
2. Shared runtime extraction — move role dispatch, evidence packet validation, auditor utilities, retry classification and provider adapters into importable packages.
3. Reusable workflow migration — add versioned reusable workflows here. Update each project's existing workflow to call a pinned reusable workflow with least-privilege permissions.
4. Integration and validation — test both projects independently, including evidence review, independent auditor, eligible auto-merge, recovery and prediction-readiness handoff.
5. Cutover — only after successful project CI and operational proof, remove duplicated agent-only implementations from source repositories. Keep project-specific wrappers and domain logic.

## Non-negotiable safety rules
- No secret values or credentials are copied. Keep credentials in GitHub/provider secret stores.
- No workflow is disabled or deleted during phases 1–4.
- No agent may approve its own engineering PR or alter owner-only controls.
- Evidence and review results are bound to the exact PR head SHA and changed-file list.
- A failed task is classified before retry. Quota exhaustion, permission denial and invalid configuration are not transient failures.
- Retries are bounded, idempotent and visible; retries must not create duplicate PRs or duplicate task ownership.
- Every task has an owner, small scope, acceptance criteria, timeout, retry budget and final outcome.
- Central workflow versions are pinned to immutable commit SHAs when called from project repositories.

## Current status
- [x] New private repository verified under the organisation.
- [x] Source repositories inventoried for agent-related workflows and code.
- [x] Shared role contract extracted into the central package with regression tests.
- [ ] Extract remaining shared agent modules and tests.
- [ ] Add reusable workflows and project integration wrappers.
- [ ] Validate both projects before retiring duplicated files.
