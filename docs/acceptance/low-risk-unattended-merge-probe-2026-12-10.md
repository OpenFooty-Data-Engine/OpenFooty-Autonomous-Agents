# Low-risk unattended merge acceptance probe

Date: 2026-12-10

## Purpose

Provide a deliberately documentation-only, low-risk pull request to verify the central control plane's unattended review-and-merge path after auditor and merger credential identities were independently verified.

## Scope

- This file is the only intended changed path.
- No application, runtime, workflow, policy, credential, provider, ledger, or production-dispatch configuration is changed.
- The probe must be reviewed against the exact pull-request head SHA.
- The configured independent auditor identity must submit an approval on that exact head.
- All repository-required checks must pass on that exact head.
- The guarded merge controller may merge only after every existing policy gate is satisfied.

## Acceptance evidence

Record the pull-request number, head SHA, exact-head check conclusions, independent auditor identity and approval, merge-controller decision, and resulting merge commit.

A skipped check, stale approval, missing identity evidence, changed head, policy mismatch, or failed check means this probe has not passed. Do not bypass or relax any gate to obtain a passing result.

## Safety boundary

This probe does not authorize production task dispatch, concurrent production workers, provider calls, paid usage, credential changes, or changes to merge policy. It must not be used to infer acceptance of high-risk changes or the two-provider high-risk review quorum.
