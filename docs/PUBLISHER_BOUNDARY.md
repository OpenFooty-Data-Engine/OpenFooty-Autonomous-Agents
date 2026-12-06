# Isolated execution and reviewable PR publishing boundary

## Required trust separation

The agent workflow has three separate trust zones:

1. **Model/proposal zone:** may produce a bounded patch proposal. It has no repository write token.
2. **Execution zone:** a caller-provisioned ephemeral, network-restricted checkout applies the patch and runs only trusted repository-configured test commands. It has no API keys, GitHub write token, provider credentials or project secrets.
3. **Publisher zone:** receives the tested text files and execution attestation. It alone holds a narrowly scoped GitHub token. It does not execute project code or tests.

`execute_patch_in_checkout` is a guardrail, not an OS sandbox. Production must use an ephemeral GitHub-hosted runner/container with restricted network access and no secrets in the execution job. A later workflow integration must enforce that boundary; this repository module does not create it automatically.

## Test attestation

A successful `ExecutionResult` binds:
- the exact checked-out base commit SHA;
- SHA-256 of the exact unified patch;
- sorted changed paths;
- successful trusted test command results;
- the final staged Git tree SHA.

The sandbox records the staged Git tree before tests, then rechecks paths, unstaged changes and the exact staged tree after tests. It rejects even a test that modifies and re-stages a file, preventing the publisher from accepting a tree different from the one that was tested.

## Publisher contract

`GitHubPullRequestPublisher.publish_pull_request`:
- accepts only the two approved OpenFooty project repositories;
- requires an exact `main` branch SHA and checks that the remote branch still points to it;
- requires successful execution evidence, matching patch digest and exact changed-file set;
- recreates the Git tree through GitHub's Git Data API and compares its SHA with the tested tree before creating a branch;
- rejects unsafe paths, non-text files, oversized payloads, and more than 20 files;
- creates a task-scoped branch and a **non-draft reviewable pull request**;
- never approves, merges, force-pushes, or writes to `main`.

If the base branch moved, the patch must be regenerated and retested from a fresh checkout. No stale test evidence is rebased automatically.

## Credential boundary

The publisher token must be a separate GitHub App installation token or fine-grained token limited to the target project repository, with Contents read/write and Pull requests read/write only. Do not pass this token to the model or execution process. The central dispatcher ledger token is not a substitute for this publisher credential.

The publisher module does not start itself, dispatch tasks, or store credentials. No live publishing occurs in CI; tests use a mocked GitHub API.

## Task completion remains a separate gate

Opening a reviewable PR is not task completion. A coordinator must wait for the PR's exact head SHA, required checks, independent evidence review and explicit owner merge policy. Failed checks create bounded repair work; quota/configuration/permission failures pause rather than trigger paid routes. The system must never auto-merge or self-approve.
