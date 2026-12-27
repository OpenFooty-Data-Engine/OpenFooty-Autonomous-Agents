# Provider adapters and $0 model policy

The runtime contains stdlib HTTP adapters for the following provider APIs:

| Provider API | Required GitHub Actions secrets/config | Protocol | $0 fleet status |
|---|---|---|---|
| Gemini | `GEMINI_API_KEY`, `GEMINI_MODEL`, `GEMINI_ZERO_COST_CONFIRMED=true` | Gemini generateContent | Eligible only when the selected model/account is on its free tier |
| Cloudflare Workers AI | `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_MODEL`, `CLOUDFLARE_ZERO_COST_CONFIRMED=true` | Workers AI run | Eligible only within the account's free allowance |
| NVIDIA | `NVIDIA_API_KEY`, `NVIDIA_FREE_MODELS`, `NVIDIA_MODEL`, `NVIDIA_ZERO_COST_CONFIRMED=true`, `NVIDIA_FREE_DATA_POLICY_CONFIRMED=true` | OpenAI-compatible chat completions, OpenAI `response_format` JSON schema | Free-tier candidate; only allowlisted models that pass the readiness preflight and a live reviewer-schema call |
| Kilo AI Gateway | Anonymous; no API key. Requires `KILO_FREE_ZERO_COST_CONFIRMED=true` and `KILO_FREE_DATA_POLICY_CONFIRMED=true` | OpenAI-compatible chat completions | Manual-only adapter, pinned to `recursive/flint-v1.1:free`; not in production role routing |
| OpenRouter | `OPENROUTER_API_KEY`, `OPENROUTER_FREE_MODELS`, `OPENROUTER_ZERO_COST_CONFIRMED=true` | OpenAI-compatible chat completions | Free-tier candidate; only model IDs ending in `:free` |
| Runcrate | `RUNCRATE_API_KEY`, `RUNCRATE_FREE_MODELS`, `RUNCRATE_ZERO_COST_CONFIRMED=true` | OpenAI-compatible chat completions | Free-tier candidate; weekly free allowance, never workspace credit |
| AI gateway | `AI_GATEWAY_BASE_URL`, `AI_GATEWAY_FREE_MODELS`, `AI_GATEWAY_ZERO_COST_CONFIRMED=true` | OpenAI-compatible chat completions | Keyless OpenAI-compatible gateway; point it at your own endpoint, no Authorization header |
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
`openfooty_agents/providers/role_routing.py`. Each role prefers Gemini or
Cloudflare, then follows the shared `FREE_PROVIDER_FALLBACKS` tail:
`nvidia, gemini, cloudflare, openrouter, runcrate, ai_gateway`.

NVIDIA leads that tail because it is the current free-tier candidate under
evaluation. The four free gateways trail the verified routes and are used only
when their zero-cost attestation and free-model allowlist are configured.

### Free-model allowlists

Each gateway requires an explicit owner allowlist: `NVIDIA_FREE_MODELS`, `OPENROUTER_FREE_MODELS`, `RUNCRATE_FREE_MODELS`, and `AI_GATEWAY_FREE_MODELS`.
The selected model must appear in its list. OpenRouter models must also end in
`:free`; the dynamic `openrouter/free` alias is rejected because its upstream
model can change without this repository's review. The documented endpoints are
pinned in code, so a `*_BASE_URL` override cannot redirect a free key to a paid
gateway.

Published free allowances are small and change without notice:

- OpenRouter: 20 requests/minute and 50 requests/day on the free pool.
- Runcrate: a weekly allowance that resets on Monday; never continue on
  workspace credit after it is exhausted.
- AI gateway: whatever quota your own gateway enforces; the adapter sends no credentials.
- NVIDIA: the API Catalog trial entitlement on the account. The allowlist is the
  owner's statement that those exact model IDs are free on that account; the
  measured per-model capability is recorded in `docs/PROVIDER_QUALIFICATION.md`.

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
- NVIDIA also requires `NVIDIA_FREE_DATA_POLICY_CONFIRMED=true`; either missing attestation disables it.
- The OpenAI-compatible adapter reads `reasoning_content` (then `reasoning`) when a reasoning model returns an empty `content`, as NVIDIA NIM and vLLM do.
- A 429/quota exhaustion skips the provider until its documented reset.
- Authentication/permission failures raise an operator alert and are never retried blindly. NVIDIA HTTP 410 is treated as an access/entitlement failure: verify hosted Public API Endpoints access for the NVIDIA organization or contact NVIDIA support; changing model IDs does not repair missing account provisioning.
- Transient transport/server failures may receive bounded retries.
- Safety refusals are terminal and must not be routed around.
- Preserve at least 15% quota headroom where the provider exposes enough data.

No API keys are required until the repository is ready for credential setup.

## Kilo anonymous free-model route (manual-only)

Kilo documents anonymous access for free models at `https://ai-gateway.kilo.ai/api/v1`, with a shared limit of 200 free-model requests per hour per source IP. The adapter intentionally pins the request to `recursive/flint-v1.1:free`, the live catalogue's coding-agent model with a 262,144-token context window. It does not use `kilo-auto/free`, which dynamically changes upstream providers and may route through NVIDIA or other providers with broader data-use terms. It also rejects other Kilo model IDs, including paid IDs and models already tested through other routes.

Kilo's live model catalogue marks Flint as potentially using prompts for training. Therefore this route is restricted to synthetic, non-sensitive engineering evaluations. Never send private repository source, unpublished project details, credentials, tokens, personal data, or confidential material. The two required flags are separate owner attestations: `KILO_FREE_ZERO_COST_CONFIRMED=true` confirms the owner accepts the exact `:free` route and its zero-price terms; `KILO_FREE_DATA_POLICY_CONFIRMED=true` confirms acceptance of the model/provider data handling. These flags do not prove the provider's live account entitlement.

The adapter sends no Authorization header, uses no dynamic router, and does not add Kilo to any production role preference list. It does not automatically retry a 429 because the free quota is shared by IP. The 200/hour published limit is not a daily allowance and cannot be treated as a guaranteed 4,800 requests/day. A durable shared quota ledger and privacy-approved data policy are prerequisites for any production routing change. JSON mode is supported; the current Flint catalogue does not advertise strict JSON-schema enforcement, so local schema validation remains mandatory and `schema_passed` remains false.

### Kilo engineering benchmark result and next candidate

The pinned Flint model passed a basic marker smoke test but **did not pass**
the synthetic engineering benchmark. Across the first five manual benchmark
runs, it repeatedly exhausted output tokens while reasoning, timed out, or
returned a malformed unified diff that could not be applied. No hidden contract
test suite was passed. Flint is therefore **not approved for engineering
dispatch** and must remain outside production role routing.

A separate manual-only evaluation workflow tests
`nvidia/nemotron-3.5-lightning:free` against the same disposable one-file
coding task. This is an isolated candidate test, not a routing change. Kilo's
live catalogue identifies the NVIDIA free endpoint as trial-only and states
that requests may be logged and used to improve NVIDIA services. Use synthetic
data only; never submit private repository source, personal data, credentials,
or confidential information. The workflow makes one request, has no retries
or paid fallback, and applies any generated patch only inside a temporary
directory. A successful result must include an applicable patch and pass every
local contract test before the model can be considered for a further,
more demanding evaluation.



## Consolidated setup checklist (only when ready)

For each provider that you have independently confirmed cannot incur charges,
add its key, model ID and matching confirmation flag to GitHub Actions secrets:

| Provider | Credential/config names | Required zero-cost confirmation |
|---|---|---|
| Gemini | `GEMINI_API_KEY`, `GEMINI_MODEL` | `GEMINI_ZERO_COST_CONFIRMED=true` |
| NVIDIA | `NVIDIA_API_KEY`, `NVIDIA_FREE_MODELS`, `NVIDIA_MODEL` | `NVIDIA_ZERO_COST_CONFIRMED=true` and `NVIDIA_FREE_DATA_POLICY_CONFIRMED=true` |
| Cloudflare | `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_MODEL` | `CLOUDFLARE_ZERO_COST_CONFIRMED=true` |
| Kilo AI Gateway | No API key; pinned model `recursive/flint-v1.1:free` | `KILO_FREE_ZERO_COST_CONFIRMED=true` and `KILO_FREE_DATA_POLICY_CONFIRMED=true` |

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

Provider failures are remembered in `state/provider-cooldowns.json`. A provider
that reports daily quota exhaustion is skipped for six hours, and a transient
failure or short rate limit is skipped for its Retry-After window (60 seconds
by default). The coordinator workflow restores and saves this file per worker
through the Actions cache, so a provider that failed in one run is not retried
blindly in the next. Ledger read or write failures never block generation.

That cache is per worker and is evicted, so it cannot be the only record.
Setting `OPENFOOTY_PROVIDER_COOLDOWN_STORE=github` (repository variable) also
stores the deadlines in `state/provider-cooldowns.json` on the private ledger
branch, written with blob-SHA compare-and-swap. Every worker then reads one
shared record, and a cache miss no longer hides an active cooldown. Reads and
writes stay best effort: a ledger outage falls back to the local file and never
blocks generation. The default is off, because each cooldown read costs one
ledger API call.

Each coordinator worker also writes `artifacts/provider-cost-report-<worker>.json`
and uploads it as a workflow artifact. The report records `paid_spend_usd: 0`,
the ready providers, per-provider call outcomes, active cooldowns, and the run
summary. It never prints credential values.

The readiness result is a configuration preflight only. A provider marked ready
has not been contacted, its live quota has not been measured, and its billing
entitlement has not been independently verified by this workflow. It must never
be treated as permission to make a paid request or as proof that the selected
model/account remains on a free tier.
