# OpenFooty autonomous-agent roster and free-provider assignments

This is the approved initial role-to-provider routing map for the OpenFooty agent fleet. The machine-readable source of truth is [`config/agent_roster.json`](../../config/agent_roster.json).

## Agent assignments

| Agent | Primary model/provider | Fallback | Main responsibility |
|---|---|---|---|
| Main Coordinator and Task Dispatcher | Gemini Flash — Google | GLM-4.7-Flash — Cloudflare | Break work into small independent tasks, assign idle agents, manage dependencies, leases, checkpoints and milestone reporting |
| Engineering and Coding | Nemotron — NVIDIA | GPT-OSS — Groq | Implement assigned code changes and focused tests |
| Independent Evidence Review | Gemini Flash — Google | Nemotron — NVIDIA | Independently verify exact-SHA evidence and prepare merge-readiness packets |
| Testing and Failure Recovery | GPT-OSS — Groq | Gemini Flash — Google | Diagnose failed checks, create repair tasks, retry within bounded budgets |
| End-to-End Readiness | Nemotron — NVIDIA | Gemini Flash — Google | Trace fixture collection through prediction, storage, final result and learning |
| Data Collection and Validation | GPT-OSS — Groq | GLM-4.7-Flash — Cloudflare | Validate payloads, provenance, duplicates, missingness and entity mapping |
| Research and Documentation | Gemini Flash — Google | GLM Flash — Z.ai | Research technical options and produce sourced implementation notes |

## Providers and free-tier policy

- **Google Gemini API:** Gemini Flash family. Free usage is model/region dependent and subject to changing quotas.
- **Groq:** GPT-OSS family. Some models have published free-tier daily request/token allowances; limits are model-specific.
- **Cloudflare Workers AI:** GLM-4.7-Flash. Free Workers AI allowance is measured in neurons and is subject to account limits.
- **NVIDIA API Catalog / NIM:** Nemotron family. Free endpoint availability and limits vary by model and account.
- **Z.ai:** GLM Flash family. Confirm the current plan allowance before enabling it as fallback.

The fleet must remain **$0-cost**: no paid calls, paid overages, or automatic upgrades. “Free” does not mean unlimited. Before production activation, check current provider quotas and model availability. Maintain 15% quota headroom where measurable, skip exhausted providers until reset, and record quota/429 events. Never keep retrying a provider after quota exhaustion.

## Secret names (values must remain in provider/GitHub secret stores)

- `GEMINI_API_KEY`
- `GROQ_API_KEY`
- `CLOUDFLARE_API_TOKEN`
- `NVIDIA_API_KEY`
- `ZAI_API_KEY`

Do not commit credentials, test keys, environment files, or tokens. A missing secret disables that provider and causes fallback routing; it must not cause paid-provider substitution.

## Routing and safety

1. Try the role's primary provider, then its declared fallbacks.
2. On quota exhaustion, skip that provider until its reset; do not retry immediately.
3. On 429, honor `Retry-After`; use another eligible provider if the task retry budget permits.
4. Retry transient network/server errors with bounded backoff.
5. Authentication/permission errors create a configuration alert and disable that provider for the task.
6. Safety refusals are terminal; do not route around them.
7. Unknown errors require diagnostics before retry.
8. Each task must retain its exact repository, commit SHA, assigned paths, acceptance criteria, checkpoint and attempt count.

## Separation of duties

- The coordinator may dispatch and report, but cannot approve or merge its own work.
- Engineering agents can modify only assigned paths.
- Evidence review is independent and read-only; it can report readiness but cannot approve, merge, or sign for the owner.
- E2E readiness agents may identify blockers but cannot weaken evidence requirements, alter prediction weights, or change football-domain invariants without owner approval.
- Data validation must preserve provider independence and must not impute missing observations.

## Operational status

This file records intended role assignments and provider preferences. It does **not** claim that all provider credentials are configured, that every model is currently available, or that live autonomous dispatch is already active. Activation requires provider connectivity/quota checks and the central dispatcher integration.
