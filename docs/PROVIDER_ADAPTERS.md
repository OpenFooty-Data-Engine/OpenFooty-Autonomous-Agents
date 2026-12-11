# Provider adapters and $0 model policy

The runtime contains stdlib HTTP adapters for the following provider APIs:

| Provider API | Required GitHub Actions secrets/config | Protocol | $0 fleet status |
|---|---|---|---|
| Gemini | `GEMINI_API_KEY`, `GEMINI_MODEL`, `GEMINI_ZERO_COST_CONFIRMED=true` | Gemini generateContent | Eligible only when the selected model/account is on its free tier |
| Cloudflare Workers AI | `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_MODEL`, `CLOUDFLARE_ZERO_COST_CONFIRMED=true` | Workers AI run | Eligible only within the account's free allowance |
| NVIDIA | `NVIDIA_API_KEY`, `NVIDIA_MODEL`, `NVIDIA_ZERO_COST_CONFIRMED=true` | OpenAI-compatible chat completions | **Dormant: hosted endpoint entitlement not verified** |\n| OpenRouter | `OPENROUTER_API_KEY`, `OPENROUTER_MODEL`, `OPENROUTER_ZERO_COST_CONFIRMED=true` | OpenAI-compatible chat completions | Adapter available for exact allowlisted `:free` models; not yet in production role routing |
| Z.ai | Not configured | OpenAI-compatible chat completions | **Disabled: no verified $0 entitlement** |
| Kimi direct API | `KIMI_API_KEY`, `KIMI_MODEL` | OpenAI-compatible chat completions | **Not eligible: direct API is pay-as-you-go** |
| DeepSeek direct API | `DEEPSEEK_API_KEY`, `DEEPSEEK_MODEL` | OpenAI-compatible chat completions | **Not eligible: direct API is pay-as-you-go** |

Kimi and DeepSeek are model families as well as API brands. Their direct API
adapters are hard-blocked in code, even if direct API keys are present or a
caller tries to inject a manual provider config. We may use those model families
later if they are served through a provider with a verified, usable free-tier
allowance. That host must be configured as the provider; direct Kimi or
DeepSeek API keys cannot trigger a request.

## Role-specific routing

The production preference lists are in
`openfooty_agents/providers/role_routing.py`. The active candidates are:

- **Coordinator:** Gemini, Cloudflare, NVIDIA.
- **Engineering:** NVIDIA, Cloudflare, Gemini.
- **Evidence review:** Gemini, Cloudflare, NVIDIA.
- **Independent auditor:** Cloudflare, Gemini, NVIDIA.
- **Testing/recovery and data validation:** Cloudflare, Gemini, NVIDIA.

These are candidate preferences, not proof that a particular model/account is
currently free. Before a provider is enabled, verify its account entitlement,
the exact model's free-tier status, and the quota. The fleet must never use
paid overages, paid fallbacks, automatic upgrades, or billing-triggering
retries. If no free provider is available, pause the task and report quota
exhaustion instead of spending money.

## Credentials and quota safety

- Keep credentials only in the private central repository's GitHub Actions
  secret store; never commit values.
- Missing credentials or a missing `*_ZERO_COST_CONFIRMED=true` flag disable that provider.
- A 429/quota exhaustion skips the provider until its documented reset.
- Authentication/permission failures raise an operator alert and are never retried blindly. NVIDIA HTTP 410 is treated as an access/entitlement failure: verify hosted Public API Endpoints access for the NVIDIA organization or contact NVIDIA support; changing model IDs does not repair missing account provisioning.
- Transient transport/server failures may receive bounded retries.
- Safety refusals are terminal and must not be routed around.
- Preserve at least 15% quota headroom where the provider exposes enough data.

OpenRouter currently permits free-model use without purchased credits, but free requests are limited to 20 per minute and 50 per day on accounts below its credit threshold. Failed attempts count toward the daily limit. The adapter therefore accepts only these exact free model IDs: `meta/muse-ember-1.1:free`, `recursive/flint-v1.1:free`, and `nvidia/nemotron-3-ultra:free`. It sends `provider.allow_fallbacks=false` so the gateway cannot silently substitute a different upstream provider.\n\nOpenRouter integration is initially disabled from role routing. A persistent daily request ledger, quota-headroom enforcement, live account verification, and benchmark results are required before enabling it for engineering. `OPENROUTER_ZERO_COST_CONFIRMED=true` is an owner attestation, not proof of free entitlement or a hard spend cap.\n\nNo API keys are required until the repository is ready for credential setup.


## Consolidated setup checklist (only when ready)

For each provider that you have independently confirmed cannot incur charges,
add its key, model ID and matching confirmation flag to GitHub Actions secrets:

| Provider | Credential/config names | Required zero-cost confirmation |
|---|---|---|
| Gemini | `GEMINI_API_KEY`, `GEMINI_MODEL` | `GEMINI_ZERO_COST_CONFIRMED=true` |
| NVIDIA | `NVIDIA_API_KEY`, `NVIDIA_MODEL` | `NVIDIA_ZERO_COST_CONFIRMED=true` |\n| OpenRouter | `OPENROUTER_API_KEY`, `OPENROUTER_MODEL` | `OPENROUTER_ZERO_COST_CONFIRMED=true` |
| Cloudflare | `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_MODEL` | `CLOUDFLARE_ZERO_COST_CONFIRMED=true` |

The confirmation flag is an explicit owner attestation, not an automated
provider billing guarantee. Set it only after confirming that billing is
disabled or paid overages cannot occur for that account/model. If that cannot
be guaranteed, leave the flag absent. Missing flags fail closed. Do not add
direct Kimi, DeepSeek or Z.ai credentials for this fleet. No API keys or
confirmation flags are required during the current development phase.


## Readiness check without API keys

The manually triggered GitHub Actions workflow
`.github/workflows/provider-readiness.yml` runs
`python -m openfooty_agents.providers.readiness`. It checks only whether
required secret names are populated and whether the zero-cost confirmation
flags are explicitly true. It makes **no network/API requests** and never prints
credential values. It is safe to run before adding any keys; the expected result
is that all providers are disabled.




Cloudflare Workers AI provides a shared free allocation of 10,000 Neurons per day, resetting at 00:00 UTC. Initial free-tier candidates are `@cf/zai-org/glm-4.7-flash` and `@cf/google/gemma-4-26b-a4b-it`. Model eligibility can change; exclude models requiring paid billing and hard-stop when the free allocation is exhausted.

The readiness result is a configuration preflight only. A provider marked ready
has not been contacted, its live quota has not been measured, and its billing
entitlement has not been independently verified by this workflow. It must never
be treated as permission to make a paid request or as proof that the selected
model/account remains on a free tier.
