# Source inventory

File names alone do not prove a file is safe to move. Each candidate must be checked for imports, secrets, project-specific assumptions, workflow permissions and test coverage.

## Shared agent candidates

### football-prediction-app
- `scripts/agent_roles/role_dispatcher.py`
- `scripts/agent_roles/pr_review.py`
- `scripts/agent_roles/merge_eligible_pr.py`
- `scripts/cloud_agent/role_contract.py`
- `test_cloud_agent_role_contract.py`
- `tests/test_agent_evidence_review_workflow.py`
- Agent evidence review, independent auditor, eligible auto-merge and retry workflows
- Autonomous-development prompt and output schema
- `docs/agents/` specifications and evidence schemas

### OpenFooty-Data-Engine
- `scripts/agent_roles/__init__.py`
- `scripts/agent_roles/pr_review.py`
- `scripts/agent_roles/merge_eligible_pr.py`
- `scripts/cloud_agent/role_contract.py`
- `test_cloud_agent_role_contract.py`
- Agent evidence review, independent auditor and eligible auto-merge workflows

## Retain in source projects
- Football provider adapters, fixture/catalogue repositories and football-domain data validation.
- Prediction-readiness domain criteria and app-specific lineup QA.
- Engine-specific provider collection and source qualification workflows.
- Project test suites, deployment workflows, repository secrets and environment configuration.
- Any workflow that is not solely agent orchestration.

## Required review for every candidate
1. Read the complete file and all local imports.
2. Identify repository names, issue numbers, workflow filenames, branch names and environment variables embedded in the implementation.
3. Separate generic logic from project-specific adapters.
4. Check for credentials, secret values, private endpoints and unsafe logging.
5. Port tests and add tests for both project configurations.
6. Update callers to pin the central reusable workflow/runtime version.
7. Run project checks before removing the original.
