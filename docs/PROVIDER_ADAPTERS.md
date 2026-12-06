# Provider adapters and $0 model policy

The runtime contains stdlib HTTP adapters for the following provider APIs:

| Provider API | Required GitHub Actions secrets/config | Protocol | $0 fleet status |
|---|---|---|---|
| Gemini | `GEMINI_API_KEY`, `GEMINI_MODEL` | Gemini generateContent | Eligible only when the selected model/account is on its free tier |
| Cloudflare Workers AI | `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_MODEL` | Workers AI run | Eligible only within the account's free allowance |
| NVIDIA | `NVIDIA_API_KEY`, `NVIDIA_MODEL` | OpenAI-compatible chat completions | Eligible only for a free NIM/API allowance |
| Groq | `GROQ_API_KEY`, `GROQ_MODEL` | OpenAI-compatible chat completions | Eligible only within the selected model's free limits |
| Z.ai | `ZAI_API_KEY`, `ZAI_MODEL` | OpenAI-compatible chat completions | Disabled unless a genuinely free account/model allowance is verified |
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
`openfooty_agents/providers/role_routing.py`. They intentionally exclude
Kimi and DeepSeek direct API endpoints:

- **Engineering:** NVIDIA, Groq, Gemini, Cloudflare, Z.ai.
- **Evidence review:** Gemini, Groq, NVIDIA, Cloudflare, Z.ai.
- **Independent auditor:** Cloudflare, Gemini, NVIDIA, Groq, Z.ai.

These are candidate preferences, not proof that a particular model/account is
currently free. Before a provider is enabled, verify its account entitlement,
the exact model's free-tier status, and the quota. The fleet must never use
paid overages, paid fallbacks, automatic upgrades, or billing-triggering
retries. If no free provider is available, pause the task and report quota
exhaustion instead of spending money.

## Credentials and quota safety

- Keep credentials only in the private central repository's GitHub Actions
  secret store; never commit values.
- Missing credentials disable that provider.
- A 429/quota exhaustion skips the provider until its documented reset.
- Authentication/permission failures raise a configuration alert.
- Transient transport/server failures may receive bounded retries.
- Safety refusals are terminal and must not be routed around.
- Preserve at least 15% quota headroom where the provider exposes enough data.

No API keys are required until the repository is ready for credential setup.
