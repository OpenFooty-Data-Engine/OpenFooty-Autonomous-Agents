# Controlled live testing

## What this stage proves

The `Controlled Live Provider Smoke Test` workflow makes exactly one real
request to one explicitly selected provider. It verifies that the selected
provider/model credentials and API protocol work from GitHub Actions.

It does **not** dispatch an agent, read or modify either football repository,
generate/apply a code patch, create a PR, or prove production orchestration.
It has no GitHub write permission, no automatic fallback, and a 64-token
response cap. The response body is not printed.

## Before triggering it

1. Independently verify that the selected provider account, region, and exact
   model are genuinely usable at $0 and cannot incur paid overages. A key or
   provider's advertised free tier is not sufficient proof.
2. Add only that provider's required credentials and model identifier as
   Actions secrets in this central repository:
   - Gemini: `GEMINI_API_KEY`, `GEMINI_MODEL`,
     `GEMINI_ZERO_COST_CONFIRMED=true`
   - NVIDIA: `NVIDIA_API_KEY`, `NVIDIA_FREE_MODELS`, `NVIDIA_MODEL`,
     `NVIDIA_ZERO_COST_CONFIRMED=true`,
     `NVIDIA_FREE_DATA_POLICY_CONFIRMED=true`
   - Cloudflare: `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`,
     `CLOUDFLARE_MODEL`, `CLOUDFLARE_ZERO_COST_CONFIRMED=true`
3. Do not add direct Kimi, DeepSeek, or Z.ai credentials. They remain disabled
   by the zero-cost policy.
4. Run **Provider Readiness Preflight** first. It makes no network requests.
5. The **Nightly provider smoke matrix** makes one bounded call per configured provider at 04:00 UTC. Unconfigured providers are skipped, not failed.
5. Then run **Controlled Live Provider Smoke Test** from Actions, select one
   provider, and check the confirmation only after verifying that no charge
   can occur.

If the account cannot guarantee $0 spend, do not add its key and do not run
the live test. The workflow intentionally makes no attempt to infer billing
entitlement from provider responses.

## Expected result

A successful run reports provider, model, and response character count only.
It does not log the response content or credentials. A failed run should be
treated as a provider/configuration failure; do not enable paid fallback or
retry quota exhaustion.

## What remains before live autonomous agent testing

A successful provider smoke test is only the first live infrastructure check.
Before real task dispatch, the project still needs:

- production orchestration connecting queue, reconnaissance, model proposal,
  isolated execution, publisher, independent review, and ledger settlement;
- an ephemeral execution worker with enforced network restrictions and no
  secrets or publisher credentials;
- separate narrowly scoped publisher and ledger credentials;
- protected auditor identity and target-repository policy;
- an end-to-end test in a disposable repository proving exact-head evidence,
  failure recovery, no recursive repair, and no paid fallback;
- monitoring and human escalation for stalled tasks, leases, quota pauses,
  and evidence failures.

Production dispatch and scheduled agent execution must remain disabled until
those gates pass. Do not use either football repository as the first live
execution target.
