# Onboarding a target repository

Execution targets are owner data. No Python change is needed for a repository
that is already in `role_contract.ALLOWED_REPOSITORIES`.

## 1. Confirm the repository is eligible

The repository must be listed in `ALLOWED_REPOSITORIES` and must not be in
`REVIEW_ONLY_REPOSITORIES`. The control-plane repository is review-only and can
never execute.

## 2. Add a reviewed policy block

Add the repository to `OPENFOOTY_RUNTIME_POLICY_JSON`:

```json
{
  "execution_targets": ["OpenFooty-Data-Engine/example-target"],
  "repositories": {
    "OpenFooty-Data-Engine/example-target": {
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

`execution_targets` is required when the policy names more than one repository.
`allowed_paths` is an optional exact-file allowlist. Omitting it keeps the
built-in profile for that repository; setting it is recommended for any new
target. The generic blocked parts, blocked filenames, and sensitive-name rules
apply to every repository.

## 3. Widen the credentials

`TARGET_REPOSITORY_READ_TOKEN` and `TARGET_REPOSITORY_PUBLISHER_TOKEN` must
cover the new repository. The read token needs Contents, Pull requests, Checks,
and Commit statuses read. The publisher token needs Contents read/write and
Pull requests read/write. Keep the auditor identity separate from the publisher.

## 4. Prepare worker dependencies

The executor runs with no network. Every import used by the target's test
command must exist in the isolated image. Follow
[WORKER_DEPENDENCIES.md](WORKER_DEPENDENCIES.md).

## 5. Run the acceptance path

1. Run **Provider Readiness Preflight** and confirm at least two ready
   providers.
2. Queue one task in the sandbox and let the full cycle finish.
3. Queue the same shape of task in the new target with `allowed_paths` limited
   to one test file.
4. Confirm the PR opens, the exact required checks pass, and the auditor
   approves at the exact head.
5. Confirm the merge gate reports the full check inventory.

## 6. Rollback

Remove the repository from `execution_targets` and redeploy the variable. The
dispatcher, queue precheck, and review reconciliation stop selecting it
immediately. Do not delete the policy block during an incident; removing the
target is enough and keeps the history auditable.
