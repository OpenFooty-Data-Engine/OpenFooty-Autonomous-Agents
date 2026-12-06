# Guarded patch execution

`openfooty_agents.execution.sandbox.execute_patch_in_checkout` is the next
execution-boundary component. It accepts only a validated patch proposal,
revalidates its JSON contract at the boundary, requires a clean Git checkout,
runs `git apply --check` before applying, and verifies all tracked and
untracked changed paths against the task allowlist.

Tests are supplied as argument arrays by trusted repository policy. Model
output's `tests` field is descriptive only and is never executed. Only
`python`, `python3`, and `pytest` executables are accepted; commands run
without a shell, with a bounded timeout, a reduced environment, and capped
captured output. A failed/timeout test or missing test command cannot return
success.

## Important deployment boundary

This module is **not itself an operating-system sandbox**. Its caller must
provision an ephemeral checkout on a restricted GitHub-hosted runner/container,
with no provider credentials, project secrets, write token, or unrestricted
network access in the execution environment. The module does not clone a repo,
push a branch, open a PR, or settle a ledger task. A separate publisher must
use a narrowly scoped token outside the test process and create a reviewable
branch/PR only after checks pass. Required PR checks must pass before the
coordinator may settle a task as complete.

Automatic dispatch remains disabled until that isolated runner and publisher
are integrated and exercised end-to-end.
