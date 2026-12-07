# Owner configuration and controlled activation

This guide records the approved human owner/auditor identity and the credentials required before any live task can be dispatched.

## Human review identity

The owner has confirmed the GitHub account `jacksonader003-ship-it` for both:
- the independent auditor allowlist (`auditor_logins`); and
- owner sign-off (`owner_logins`).

The account must approve the exact current pull-request head. The reviewer must not be the pull-request author.

## Separate publisher identity is mandatory

Do **not** use a personal access token owned by `jacksonader003-ship-it` as `TARGET_REPOSITORY_PUBLISHER_TOKEN`. A pull request created with that credential will be authored by the same account, and GitHub will not allow that account to approve its own pull request. That would make the required independent review impossible.

Use a dedicated GitHub bot user account and a fine-grained personal access token for publishing. Keep the owner account as the human auditor. The current coordinator can run for up to four hours, while GitHub App installation tokens expire after one hour; this workflow does not yet refresh App tokens during a run. Do not substitute a short-lived App token as the static publisher secret. A future App-based implementation must mint fresh installation tokens on demand. Limit the bot token to the approved target repositories and only the permissions needed to read/write repository contents and create/read pull requests.

## Required central repository secrets

Configure these in the autonomous-agent repository's **Settings → Secrets and variables → Actions → Secrets**:

| Secret | Identity / minimum access |
| --- | --- |
| `TARGET_REPOSITORY_READ_TOKEN` | Read-only access to target repository contents and PR/check evidence. |
| `TARGET_REPOSITORY_PUBLISHER_TOKEN` | Fine-grained PAT owned by the dedicated bot user; target Contents read/write and Pull requests read/write. Must not be the auditor identity. |
| `GEMINI_API_KEY` | Only after the exact model/account free entitlement is verified. |
| `CLOUDFLARE_API_TOKEN` | Only after exact account/model free allowance and overage controls are verified. |
| `CLOUDFLARE_ACCOUNT_ID` | Cloudflare account identifier used by the Workers AI endpoint. |
| `NVIDIA_API_KEY` | Keep absent/inactive until NVIDIA enables endpoint access and free entitlement is verified. |

Never put credential values in issues, task descriptions, commits, runtime-policy JSON, logs, or chat.

## Required Actions variables

Configure these in **Settings → Secrets and variables → Actions → Variables** only after reviewing the scope:

- `OPENFOOTY_RUNTIME_POLICY_JSON`: JSON copied from the reviewed runtime policy, with only explicitly approved target repositories.
- `OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED`: keep unset or `false`; set to `true` only after the complete live acceptance evidence has been reviewed and the owner deliberately approves activation.
- `GEMINI_ZERO_COST_CONFIRMED`, `CLOUDFLARE_ZERO_COST_CONFIRMED`, and `NVIDIA_ZERO_COST_CONFIRMED`: set to `true` only after independently verifying that the exact account/model cannot incur paid charges.
- `GEMINI_FREE_MODELS`: exact Gemini models confirmed free for the account/project.
- `CLOUDFLARE_MODEL`: exact tested Cloudflare model.
- `NVIDIA_MODEL`: keep unset until NVIDIA access is fixed.

The runtime policy example sets `auditor_logins` and `owner_logins` to `jacksonader003-ship-it`, and requires owner sign-off for every target task. It lists the two football repositories as policy examples only. Do not copy that example into the live Actions variable or submit tasks against those repositories while they remain paused. A disposable test repository must first be created, explicitly allowlisted in the runtime, and assigned its own trusted checks.

## Provider status at the time of this guide

- **Cloudflare:** one controlled live smoke request succeeded. Cloudflare documents 10,000 Neurons/day on the Workers Free plan; usage above that requires upgrading to Workers Paid, where usage above the allowance is billed. To preserve the $0 policy, verify the account is on the Workers Free plan, do not upgrade, and use only Free-plan-eligible models such as GLM-4.7 Flash or Gemma 4 26B. If the account is on Workers Paid, do not activate this provider. [Pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/) · [Free-plan model eligibility](https://developers.cloudflare.com/changelog/post/2026-07-28-models-require-workers-paid/)
- **Gemini:** Google lists Gemini 3.8 Flash as free of charge on the Standard Free Tier. The model configuration is present, but recent controlled smoke attempts failed with transient connection-level errors. Connectivity is not verified. Keep the project on the Free Tier; do not upgrade or enable paid-tier routing. [Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing/)
- **NVIDIA:** hosted endpoint access is blocked by an NVIDIA-side permission/endpoint issue. Keep it inactive pending support resolution.
- **Groq, direct Kimi, and direct DeepSeek:** not in the approved provider roster.


## Dispatch safety state

The owner confirmed on 2026-12-07 that both repository Actions variables are set to `false`:

- `OPENFOOTY_PRODUCTION_DISPATCH_ENABLED=false`
- `OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED=false`

This is the correct safe state. The coordinator requires both variables to be exactly `true`; neither can activate it alone. The owner supplied this confirmation in the project conversation; the GitHub connector cannot read repository variable values, so this is not independently API-verified.

## Activation gate

Keep both `OPENFOOTY_PRODUCTION_DISPATCH_ENABLED` and `OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED` unset or `false`. The coordinator now requires both to be exactly `true`, so an accidentally enabled legacy dispatch variable alone cannot start work. Do not activate scheduled dispatch merely because the offline tests or a provider smoke test pass.

Before activation, complete all of the following:
1. Create a dedicated bot GitHub user, then add separate read-only and publisher fine-grained PATs restricted to the disposable test repository. The publisher identity must differ from the auditor.
2. Create a private disposable test repository under the organisation, add its trusted CI checks, and explicitly allowlist it in the runtime. Publish a policy containing only that target; do not use either paused football repository.
3. Verify zero-cost entitlements and hard-stop controls for every enabled provider; otherwise use the deterministic offline executor for infrastructure-only testing.
4. Complete a live end-to-end acceptance run: task intake, fresh reconnaissance bound to base SHA, scoped patch, isolated worker, trusted tests, attestation, PR publication, exact-head checks, owner/auditor approval, and ledger settlement.
5. Demonstrate bounded failure recovery, no recursive repair, no paid fallback/overage, and no secret leakage.
6. Review the complete evidence packet before explicitly enabling production dispatch.

The seven roster entries are role definitions routed through one serialized coordinator pilot; they are not seven simultaneously running processes. The scheduled coordinator handles up to five task attempts per run, subject to its four-hour timeout.
