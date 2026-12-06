# Provider adapters and agent assignments

The runtime has stdlib HTTP adapters for the following provider families:

| Provider | Required GitHub Actions secrets/config | Protocol |
|---|---|---|
| Gemini | `GEMINI_API_KEY`, `GEMINI_MODEL` | Gemini generateContent |
| Cloudflare Workers AI | `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_MODEL` | Workers AI run |
| NVIDIA | `NVIDIA_API_KEY`, `NVIDIA_MODEL` | OpenAI-compatible chat completions |
| Groq | `GROQ_API_KEY`, `GROQ_MODEL` | OpenAI-compatible chat completions |
| Z.ai | `ZAI_API_KEY`, `ZAI_MODEL` | OpenAI-compatible chat completions |
| Kimi (Moonshot AI) | `KIMI_API_KEY`, `KIMI_MODEL` | OpenAI-compatible chat completions |
| DeepSeek | `DEEPSEEK_API_KEY`, `DEEPSEEK_MODEL` | OpenAI-compatible chat completions |

Default API bases: Kimi `https://api.moonshot.ai/v1`; DeepSeek
`https://api.deepseek.com`. Optional endpoint overrides are supported using
`KIMI_BASE_URL` and `DEEPSEEK_BASE_URL`, like the existing OpenAI-compatible
providers.

## Role-specific assignment

The default role preference lists are defined in
`openfooty_agents/providers/role_routing.py`:

- **Engineering agents:** DeepSeek first, Kimi second; then Groq, Gemini,
  Cloudflare, NVIDIA and Z.ai.
- **Evidence-review agents:** Kimi first, Gemini second, DeepSeek third; then
  the remaining configured providers.
- **Independent auditor:** Gemini first, Kimi second, DeepSeek third; then
  the remaining configured providers.

This keeps the auditor's first-choice provider distinct from the engineering
agent's default and gives evidence review a Kimi-first route. The lists are
preferences only; availability and quota are checked at runtime. A configured
provider is not assumed free or unlimited. Unknown roles fail closed.

## Quota and safety policy

Adapters perform one request and do not silently retry. The coordinator treats
429 as quota exhaustion and moves to the next configured provider; never assume
a free plan is unlimited. A 401/403 blocks for operator diagnosis, transient
transport/server failures may receive bounded retries, and safety refusals must
not be routed around.

Never commit secret values. Store credentials only in the private central
repository's GitHub Actions secret store. Before enabling either provider,
verify current account eligibility, model availability and quota in that
provider's own console. These adapters do not guarantee free usage or access.
