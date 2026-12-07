# Controlled one-shot sandbox dispatch

This workflow provides a **single, manually approved sandbox-only execution path** for the first real agent task. It does not turn on the scheduled production coordinator and does not change either production-dispatch repository variable.

## Workflow

Run **Actions → Controlled sandbox-only agent cycle → Run workflow**:

- Check `confirm_sandbox_only` only for the queued `issue-75` task.
- Check `confirm_zero_cost_provider` only after confirming at least one selected Gemini or Cloudflare provider/model is free for this exact account and paid overages/automatic upgrades are disabled.
- Select one Gemini model from the six-model owner-maintained allowlist. The default is `gemini-3.1-flash-lite`. The workflow checks the selected model against `GEMINI_FREE_MODELS` before any request.
- The workflow refuses to run unless the central runtime policy contains exactly the private sandbox target, the owner/auditor identity is configured, the ledger contains exactly `issue-75`, and its only writable path is `tests/test_agent_sandbox.py`.
- For this one-shot engineering task, the selected Gemini model is tried first and Cloudflare is the only fallback. NVIDIA is intentionally not passed to this workflow while its hosted inference access remains unresolved. The normal engineering provider preference order is unchanged outside this controlled run.
- The provider adapter still requires its explicit zero-cost confirmation environment variable. Gemini/Cloudflare fallback is limited to those configured providers; direct Kimi, DeepSeek and Z.ai remain disabled.

## Lifecycle

The workflow can be run again after the task PR is published and the owner/auditor review is completed. On the second run, the guard accepts the same task in `awaiting_review` state and the coordinator reconciles exact-head checks and review evidence before settling the ledger.

The target repository requires owner sign-off from `jacksonader003-ship-it`; that approval must be made by the owner in GitHub on the exact PR head. The workflow cannot impersonate the owner.

## Safety boundary

- Manual `workflow_dispatch` only; no schedule.
- Both `OPENFOOTY_PRODUCTION_DISPATCH_ENABLED` and `OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED` remain false.
- The ledger guard requires exactly one task, `issue-75`, in the dedicated sandbox.
- The target path is fixed to `tests/test_agent_sandbox.py`.
- Strict $0 cost policy is rechecked before task execution.
- The worker remains disposable, network-restricted and credential-free.
- Neither paused football repository is in scope.
