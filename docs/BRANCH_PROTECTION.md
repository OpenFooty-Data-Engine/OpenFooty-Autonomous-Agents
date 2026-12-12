# Branch protection review

The merge gate trusts the exact check inventory in the runtime policy. Branch
protection must agree with it.

## For every target repository

- Protect the default branch. Require pull requests and at least one approval.
- Require the exact check names listed in `required_checks`. Do not add extra
  required checks that the policy does not know; the gate would wait forever.
- Dismiss stale approvals when new commits are pushed.
- Require approval from someone other than the last pusher.
- Block force pushes and branch deletion.
- Restrict who can push to the protected branch to the automation identity and
  the owner.

## For the control plane

- Keep `main` protected and require the `unit-tests`, `offline-runtime-acceptance`,
  and `dispatch` checks.
- Keep the independent-review dispatch workflow as a required check only after
  its exit semantics are fixed; until then it reports a red run when a reviewed
  PR is waiting for repair, which is not a code failure.
- Review the required-check list after any workflow rename.
