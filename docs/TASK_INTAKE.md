# Submitting agent tasks

The task intake CLI validates a JSON task definition and stores it in the private
agent-ledger branch at state/task-ledger.json. It does not start agents or
execute code. The coordinator performs fresh repository reconnaissance and
commit pinning before any task can be claimed.

## Task definition

Create a UTF-8 JSON file using only this schema:

    {
      "task_id": "audit-provider-readiness",
      "repository": "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox",
      "title": "Audit provider readiness handling",
      "role": "engineering",
      "priority": 2,
      "work_items": [
        {
          "item_id": "sandbox-check",
          "title": "Extend the sandbox acceptance test",
          "paths": ["tests/test_agent_sandbox.py"],
          "acceptance_criteria": ["The new assertion passes in sandbox-tests"]
        }
      ],
      "acceptance_criteria": [
        "Change is limited to the declared paths",
        "Required tests pass"
      ],
      "dependencies": [],
      "max_attempts": 3
    }

The only currently approved target is the disposable sandbox repository,
and its only permitted patch path is `tests/test_agent_sandbox.py`. Do not
submit tasks for either paused football repository. Each work item must have
unique paths and explicit acceptance criteria. The task intake policy rejects secrets, generated/data directories,
dependency manifests, protected agent workflows and paths outside the
repository-specific allowlist. Maximum scope is 15 paths; the default chunk
size is two work items per task.

Assignable seats are coordinator, engineering, evidence_review, testing_recovery,
e2e_readiness, data_validation, research_docs, and data_completion. The
`data_completion` seat investigates publicly accessible evidence and writes
validation reports or decision packets; it cannot propose a patch, publish a PR,
approve, merge, or change the control plane. The independent auditor is not a
task assignee and cannot be selected for ordinary work.

Unsupported fields such as status, owner, provider keys, scan IDs, shell
commands or credentials are rejected. Reconnaissance is generated fresh by
the coordinator and must not be supplied by the task author.

## Submit

Run:

    python -m openfooty_agents.coordinator.intake_cli task.json

The process needs GITHUB_TOKEN with contents: write on the central
OpenFooty-Autonomous-Agents repository. In GitHub Actions, grant only
permissions: contents: write and map the workflow token to the
GITHUB_TOKEN environment variable. No provider API key is required for
task intake.

A successful response lists the task IDs created and whether the request was
an idempotent repeat. A duplicate ID with changed content, partial duplicate
chunks, or a ledger CAS conflict fails without a partial write.

## Important

Task submission only queues work. It does not enable production dispatch,
create a PR, merge code, or change either football project. Production
activation remains blocked until the separate isolated execution, credential
separation, trusted review, monitoring and controlled live acceptance gates
are completed.


## Phone-friendly GitHub issue form

Use the repository's Agent task issue template. It collects the target
repository, priority, independent work items as JSON, acceptance criteria,
dependencies and retry limit. Opening an issue with the Agent Task title
automatically runs the task-intake workflow. On success, the workflow comments
with the queued task IDs. If validation or the ledger write fails, it reports
that the task was not confirmed as queued.

The workflow has only central-repository contents and issue write permissions.
It uses the built-in GITHUB_TOKEN to update the private ledger branch; it does
not receive provider API keys or target-repository write credentials. The
workflow only queues tasks. It does not dispatch agents or change a project.


The GitHub issue form includes an Agent seat dropdown. Code-patch generation is
additionally checked against the role contract: only seats granted the
PROPOSE_PATCH action may call the code-patch generator. Evidence review,
end-to-end readiness, coordinator and auditor seats must use their separate
report/decision workflows rather than code-patch generation.
