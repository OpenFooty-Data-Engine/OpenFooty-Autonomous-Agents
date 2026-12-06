# Provider adapter configuration

The runtime provides small HTTP adapters for these provider families:

| Provider | Required secrets/config | Protocol |
|---|---|---|
| Gemini | `GEMINI_API_KEY`, `GEMINI_MODEL` | Gemini generateContent |
| Cloudflare Workers AI | `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_MODEL` | Workers AI run |
| NVIDIA | `NVIDIA_API_KEY`, `NVIDIA_MODEL` | OpenAI-compatible chat completions |
| Groq | `GROQ_API_KEY`, `GROQ_MODEL` | OpenAI-compatible chat completions |
| Z.ai | `ZAI_API_KEY`, `ZAI_MODEL` | OpenAI-compatible chat completions |

Optional endpoint overrides are `NVIDIA_BASE_URL`, `GROQ_BASE_URL` and
`ZAI_BASE_URL`. Never commit secret values. Set secrets only in the private
central repository's GitHub Actions secret store.

## Important quota policy

An adapter performs one request and does not silently retry. The coordinator
must classify 429 as quota exhaustion and move to the next configured provider;
do not assume any free plan is unlimited. A 401/403 blocks for operator
diagnosis, transient transport/server failures may receive bounded retries,
and safety refusals must not be routed around.

Provider/model availability, free-tier limits and endpoint entitlements change.
Before enabling a provider, verify its current free-tier eligibility and model
access in that provider's account. The adapter code does not guarantee free
usage, account access, or remaining quota.

## Scope

These are transport adapters only. They do not yet select a role-specific model,
manage quota telemetry, implement a long-running lease heartbeat, or activate
a scheduled dispatcher workflow.
