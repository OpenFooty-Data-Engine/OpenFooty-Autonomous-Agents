# Onboarding a target repository

Execution targets are owner data. No Python change is needed for a repository
in the `OpenFooty-Data-Engine` organization.

## 1. Confirm the repository is eligible

`ALLOWED_ORGANIZATIONS` admits every repository in
`OpenFooty-Data-Engine`; `ALLOWED_REPOSITORIES` records the repositories that
are already onboarded. The control-plane repository is in
`REVIEW_ONLY_REPOSITORIES` and can never execute.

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

### Declaring an acceptance contract

`trusted_test_commands` prove the suite runs. They do not prove the requested
test was written: a patch can append `def test_x(self): self.assertTrue(True)`
and pass. An `acceptance_contracts` block closes that gap for a work item,
deterministically and without a model:

```json
"acceptance_contracts": {
  "example-item-id": {
    "target_paths": ["tests/test_example.py"],
    "require_added_tests": ["test_new_behaviour"],
    "preserve_tests": ["test_existing_behaviour"],
    "require_fragments": {
      "test_new_behaviour": ["self.assertEqual(result, expected)"]
    },
    "require_module_imports": ["json"]
  }
}
```

The contract is checked after the patch applies and before anything is
published. A patch fails when it changes a path outside `target_paths`, does not
add a required test, adds a test whose assertions are all literals
(`assertTrue(True)`), omits a required fragment, rewrites a preserved test, or
misses a required import. The repair feedback shown to the model is generated
from the contract, so the two cannot drift.

A malformed contract stops the policy from loading, and a contract that targets
a path outside `allowed_paths` is rejected.

A work item with no contract gets no semantic check. That is deliberate: the
contract covers what can be stated mechanically, and pretending to grade prose
would be worse than saying nothing. Declare one wherever the acceptance
criteria name a file, a test, or an expression.

### Merge policy and review intake

`config/merge_policy.json` admits the whole organization through
`"OpenFooty-Data-Engine/*"`. `required_checks_by_repository` accepts an exact
repository entry or the `"OpenFooty-Data-Engine/*"` default. The default is
`test`; add an exact entry when a repository uses a different check name.
Without a matching entry the merge gate stays closed.

Add the repository to `review_intake_repositories` to receive independent
exact-head reviews. Review intake is a separate, curated list because it scans
open pull requests on every dispatch; the current list covers the control plane
and the sandbox. Future repositories still need an entry here even though task
intake already admits them through `ALLOWED_ORGANIZATIONS`, and the publisher
and auditor tokens must grant access to the repository first.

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
