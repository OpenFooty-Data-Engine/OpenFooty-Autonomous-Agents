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

## Disposable container launcher

`openfooty_agents.execution.isolated_worker.run_isolated_patch` now provides
the Docker launch boundary for this executor. It mounts only the target
checkout, the bounded patch proposal and the reviewed execution policy. The
container has no network, a read-only root filesystem, a writable checkout
mount, a temporary `/tmp`, dropped Linux capabilities, no-new-privileges,
and bounded process, memory, CPU and wall-clock resources. The container runs
as the calling non-root UID/GID. The Docker CLI receives a minimal host
environment, and no host environment variables are passed into the container.

Build the image from `.github/isolated-worker.Dockerfile` before invoking the
launcher. The caller must supply `allowed_paths` and
`trusted_test_commands` from reviewed repository policy; never derive test
commands from task text or model output. The launcher returns the same
base-SHA, patch-digest, changed-path and tested-tree attestation consumed by
the separate publisher.

This is a callable isolation component, not yet a production dispatcher
workflow. The caller must still obtain a read-only checkout, select the
reviewed target-repository test policy, keep publisher and ledger credentials
outside the worker, and connect the returned attestation to the publisher.
The worker image build and Docker daemon are part of the trusted host boundary.

