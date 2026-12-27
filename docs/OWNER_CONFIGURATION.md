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
| `TARGET_REPOSITORY_READ_TOKEN` | Fine-grained PAT for the bot user, restricted to the sandbox: **Contents: read**, **Pull requests: read**, **Checks: read**, **Commit statuses: read**. |
| `TARGET_REPOSITORY_PUBLISHER_TOKEN` | A separate fine-grained PAT for the same bot user, restricted to the sandbox: **Contents: read/write**, **Pull requests: read/write**. The bot identity must not be the auditor identity. |
| `GEMINI_API_KEY` | Only after the exact model/account free entitlement is verified. |
| `CLOUDFLARE_API_TOKEN` | Only after exact account/model free allowance and overage controls are verified. |
| `CLOUDFLARE_ACCOUNT_ID` | Cloudflare account identifier used by the Workers AI endpoint. |
| `NVIDIA_API_KEY` | Candidate provider: add only after NVIDIA endpoint access and the exact account/model free entitlement are verified. |
| `OPENROUTER_API_KEY` | Free-tier gateway candidate; only model IDs ending in `:free` are accepted. |
| `RUNCRATE_API_KEY` | Free-tier gateway candidate; stop at the weekly free allowance and never use workspace credit. |
| `AI_GATEWAY_BASE_URL` | Base URL of your own OpenAI-compatible gateway. The `ai_gateway` entry is keyless and sends no Authorization header. |
| `OPENHANDS_API_KEY` | OpenHands Cloud app-server key for the agent-runtime candidate. Add it only after confirming the account allowance; see [OpenHands agent runtime](OPENHANDS_AGENT.md). |
| `OPENHANDS_ZERO_COST_CONFIRMED` | Set to `true` only after confirming that the OpenHands account cannot incur spend this repository has not approved. The adapter refuses every call without it. |

Never put credential values in issues, task descriptions, commits, runtime-policy JSON, logs, or chat.


### Creating the bot credentials

1. Create a dedicated GitHub bot user (or use an existing organisation-controlled automation user). Do not use `jacksonader003-ship-it` for publishing.
2. Add that bot as a collaborator to `OpenFooty-Agent-Sandbox` with **Write** access. Do not grant organisation owner/admin access.
3. While signed in as the bot, create two fine-grained PATs at [GitHub fine-grained token settings](https://github.com/settings/personal-access-tokens/new). Set resource owner to `OpenFooty-Data-Engine`, repository access to **Only select repositories → OpenFooty-Agent-Sandbox**, and an expiry date.
4. For the read token, grant only Contents read, Pull requests read, Checks read, and Commit statuses read.
5. For the publisher token, grant only Contents read/write and Pull requests read/write.
6. Add the two token values as the correspondingly named Actions secrets in this central repository. Never paste them into issues or chat.

The bot is the PR author; `jacksonader003-ship-it` remains the independent reviewer and owner signer.

## Required Actions variables

Configure these in **Settings → Secrets and variables → Actions → Variables** only after reviewing the scope:

- `OPENFOOTY_RUNTIME_POLICY_JSON`: JSON copied from the reviewed runtime policy, with only explicitly approved target repositories. `execution_targets` names the repositories that may run tasks; a policy that lists more than one repository must name them. Each target may set `allowed_paths` to the exact files it may change.
- `OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED` and `OPENFOOTY_PRODUCTION_DISPATCH_ENABLED`: the live owner switch. Both must be `true` for the coordinator cycle to run, and both must agree with the decision recorded in `config/activation.json`.

## Recorded activation state

`config/activation.json` is the reviewed record of what the owner decided; the repository variables are the live switch. The cycle's first step runs `python -m openfooty_agents.coordinator.production_cycle --check-activation`, which fails the run when a variable disagrees with the record, when a variable holds an unrecognised value, or when the record is malformed. A silent drift between documentation, variables and behaviour is therefore reported as a failed step instead of being inferred from whether a job happened to execute.

To change activation, change the variables and `config/activation.json` in the same pull request, so the record and the switch are reviewed together. Values are booleans and variable names only; the record never holds credentials.

Current record: production dispatch **enabled**, review repair **enabled**, recorded 2026-12-12 for the controlled sandbox pilot.
- `GEMINI_ZERO_COST_CONFIRMED`, `CLOUDFLARE_ZERO_COST_CONFIRMED`, `NVIDIA_ZERO_COST_CONFIRMED`, `OPENROUTER_ZERO_COST_CONFIRMED`, `RUNCRATE_ZERO_COST_CONFIRMED`, `AI_GATEWAY_ZERO_COST_CONFIRMED`, and `NVIDIA_FREE_DATA_POLICY_CONFIRMED`: set to `true` only after independently verifying that the exact account/model cannot incur paid charges and that the provider's free data policy is acceptable.
- `OPENROUTER_FREE_MODELS`, `RUNCRATE_FREE_MODELS`, and `AI_GATEWAY_FREE_MODELS`: comma-separated exact free model IDs. A gateway stays disabled while its list is empty or the selected model is not in it.
- `GEMINI_FREE_MODELS`: exact Gemini models confirmed free for the account/project.
- `CLOUDFLARE_MODEL`: exact tested Cloudflare model.
- `NVIDIA_FREE_MODELS`: comma-separated exact free NVIDIA model IDs. The provider stays disabled while its list is empty or the selected model is not in it.
- `NVIDIA_MODEL`: exact NVIDIA model used where a caller passes no per-role model; it must appear in `NVIDIA_FREE_MODELS`.

The runtime policy example sets `auditor_logins` to `CyGhJa002` and lists only `OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox`. `execution_targets` selects the sandbox, and `allowed_paths` restricts it to `tests/test_agent_sandbox.py`. To add a second project, add its reviewed repository block and name it in `execution_targets`; the dispatcher, queue precheck, and review reconciliation all follow that list. A multi-repository policy that omits `execution_targets` is rejected, and review-only repositories can never be execution targets. Adding a target also requires widening `TARGET_REPOSITORY_READ_TOKEN` and `TARGET_REPOSITORY_PUBLISHER_TOKEN` to that repository; the runtime cannot use access the credentials do not have.

## Provider status at the time of this guide

- **Cloudflare:** one controlled live smoke request succeeded. Cloudflare documents 10,000 Neurons/day on the Workers Free plan; usage above that requires upgrading to Workers Paid, where usage above the allowance is billed. To preserve the $0 policy, verify the account is on the Workers Free plan, do not upgrade, and use only Free-plan-eligible models such as GLM-4.7 Flash or Gemma 4 26B. If the account is on Workers Paid, do not activate this provider. [Pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/) · [Free-plan model eligibility](https://developers.cloudflare.com/changelog/post/2026-07-28-models-require-workers-paid/)
- **Gemini:** Google lists Gemini 3.8 Flash as free of charge on the Standard Free Tier. The model configuration is present, but recent controlled smoke attempts failed with transient connection-level errors. Connectivity is not verified. Keep the project on the Free Tier; do not upgrade or enable paid-tier routing. [Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing/)
- **NVIDIA:** four allowlisted models answer the reviewer contract and the code-patch contract; see the sweep in `docs/PROVIDER_QUALIFICATION.md`. `NVIDIA_FREE_MODELS` and both attestations are set, so the provider is ready. It is last in every roster seat list, and third in the shared free-gateway order after Cloudflare and Gemini, which is the order the runtime actually iterates. `nvidia/nemotron-3.5-bolt-e4b` answers HTTP 400 `DEGRADED` and is recorded as unavailable, not routed.
- **OpenRouter:** free-tier candidate limited to model IDs ending in `:free` (20 RPM, 50 requests/day). Never use the dynamic `openrouter/free` alias.
- **Runcrate:** free-tier candidate with a weekly allowance that resets Monday. Do not continue on workspace credit after the free allowance is exhausted.
- **AI gateway:** keyless client entry, renamed from `ai_sdk` so that `AI SDK` now names only `packages/ai-runtime`. Set `AI_GATEWAY_BASE_URL` to your own OpenAI-compatible gateway; the adapter sends no credentials and only uses models on `AI_GATEWAY_FREE_MODELS`.
- **OpenHands:** agent-runtime candidate, registered but disabled. It runs one bounded conversation per task and its reply is an untrusted proposal; it is never a reviewer lane, publisher, merger or ledger writer. It stays disabled until `OPENHANDS_ZERO_COST_CONFIRMED` is set and the bounded smoke probe in [OpenHands agent runtime](OPENHANDS_AGENT.md) succeeds.
- **Groq, Mistral, SiliconFlow, and Requesty:** not in the approved provider roster. **Direct Kimi and direct DeepSeek:** not in the approved provider roster.


## Dispatch safety state

The owner confirmed on 2026-12-07 that both repository Actions variables are set to `false`:

- `OPENFOOTY_PRODUCTION_DISPATCH_ENABLED=false`
- `OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED=false`

This is the correct safe state. The coordinator requires both variables to be exactly `true`; neither can activate it alone. The owner supplied this confirmation in the project conversation; the GitHub connector cannot read repository variable values, so this is not independently API-verified.

## Activation gate

Keep both `OPENFOOTY_PRODUCTION_DISPATCH_ENABLED` and `OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED` unset or `false`. The coordinator now requires both to be exactly `true`, so an accidentally enabled legacy dispatch variable alone cannot start work. Do not activate scheduled dispatch merely because the offline tests or a provider smoke test pass.

Before activation, complete all of the following:
1. Create a dedicated bot GitHub user, then add separate read-only and publisher fine-grained PATs restricted to the disposable test repository. The publisher identity must differ from the auditor.
2. Create the private `OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox` repository under the organisation and add the `sandbox-tests` check. The central runtime is now preconfigured to allow only this repository and only `tests/test_agent_sandbox.py`.
3. Verify zero-cost entitlements and hard-stop controls for every enabled provider; otherwise use the deterministic offline executor for infrastructure-only testing.
4. Complete a live end-to-end acceptance run: task intake, fresh reconnaissance bound to base SHA, scoped patch, isolated worker, trusted tests, attestation, PR publication, exact-head checks, owner/auditor approval, and ledger settlement.
5. Demonstrate bounded failure recovery, no recursive repair, no paid fallback/overage, and no secret leakage.
6. Review the complete evidence packet before explicitly enabling production dispatch.

The seven roster entries are role definitions routed through one serialized coordinator pilot; they are not seven simultaneously running processes. The scheduled coordinator handles up to five task attempts per run, subject to its four-hour timeout.
