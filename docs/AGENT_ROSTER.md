# OpenFooty autonomous-agent roster and free-provider assignments

The machine-readable source of truth is [`config/agent_roster.json`](../config/agent_roster.json).
The fleet is strictly **$0-cost**: paid API calls, paid overages, and automatic
upgrades are prohibited.

## Agent assignments

| Agent | Primary provider/model family | Free fallback(s) | Main responsibility |
|---|---|---|---|
| Main Coordinator and Task Dispatcher | Google Gemini Flash | Cloudflare Workers AI (GLM family) | Split tasks, assign idle agents, manage dependencies, leases and milestones |
| Engineering and Coding | NVIDIA NIM (Nemotron family) | Cloudflare Workers AI (GLM-4.7 Flash or Gemma 4 26B), Google Gemini Flash | Implement bounded changes and focused tests |
| Independent Evidence Review | Google Gemini Flash | NVIDIA NIM (Nemotron family) | Independently verify exact-SHA evidence and prepare review packets |
| Independent Pull Request Auditor | Google Gemini 3.8 Flash (`gemini-3.8-flash`) | Cloudflare Workers AI Gemma 4 26B (`@cf/google/gemma-4-26b-a4b-it`) | Review every pull request diff, refuse approval while an actionable defect remains, and require both model passes for high-risk changes |
| Testing and Failure Recovery | Cloudflare Workers AI (GLM-4.7 Flash) | Google Gemini Flash, NVIDIA Nemotron | Diagnose failures and create minimal repair tasks |
| End-to-End Readiness | NVIDIA NIM (Nemotron family) | Google Gemini Flash | Trace fixture collection through prediction, storage, final result and learning |
| Data Collection and Validation | Cloudflare Workers AI (Gemma 4 26B or GLM-4.7 Flash) | Google Gemini Flash, NVIDIA Nemotron | Validate payloads, provenance, duplicates, missingness and entity mapping |
| Research and Documentation | Google Gemini Flash | Cloudflare Workers AI (GLM-4.7 Flash or Gemma 4 26B), NVIDIA Nemotron | Research technical options and produce sourced notes |
| Data Completion Investigation | Google Gemini 3.8 Flash (`gemini-3.8-flash`) | Cloudflare Workers AI Gemma 4 26B (`@cf/google/gemma-4-26b-a4b-it`), Google Gemini 3.6 Flash | Find incomplete football records, investigate cited public evidence, and emit validated completion candidates without writing canonical data |

The table is the intended seat ownership. `config/agent_roster.json` is the
executable record, and it puts NVIDIA last in every seat's fallback list until
the per-model measurements in `docs/PROVIDER_QUALIFICATION.md` justify moving it
forward.

## NVIDIA NIM free models

Two allowlisted models answer both the reviewer contract and the code-patch
contract, so they are allocated as the last fallback on these seats:

- `nvidia/nemotron-3.5-super-vl-120b-a12b`: evidence review, PR audit, validation,
  completion, coordinator, research, documentation and auditor fallback.
- `thinkingmachines/inkling-2-mini`: engineering, testing and failure recovery.


`nvidia/nemotron-3-ultra-550b-a55b` answered in 24s to 47s and then hung on
every attempt, `nvidia/nemotron-3.5-bolt-e4b` answers HTTP 400 `DEGRADED`,
`moonshotai/kimi-k3.1-pro` answered HTTP 503 on 3 of 6 live attempts, and
`thinkingmachines/inkling-2-small`, `minimaxai/minimax-m3.1-flash` and
`z-ai/glm-5.3-flash` cannot answer a review inside a bounded lane. All six are
recorded in the roster with the measured reason and are never routed.

## Cloudflare Workers AI free models

Cloudflare documents a shared free allocation of 10,000 Neurons per day, resetting at 00:00 UTC. The initial model candidates are `@cf/zai-org/glm-4.7-flash` for fast tool-use and coding tasks and `@cf/google/gemma-4-26b-a4b-it` for reasoning and review. Model/account access and remaining allowance must be checked before use; the router must stop at the free allocation and must not trigger paid overages.

## Model placement

Each roster seat names an exact `model_id` for its primary route and for every
fallback, so a review or a patch is never silently served by a cheaper model
than the seat was given.

| Seat | Gemini | Cloudflare Workers AI |
|---|---|---|
| Coordinator, engineering, engineering2, testing recovery | `gemini-3.8-flash` | `@cf/zai-org/glm-4.7-flash` (coding and tool use) |
| Evidence review, auditor, e2e readiness, data validation, research and docs | `gemini-3.8-flash` | `@cf/google/gemma-4-26b-a4b-it` (reasoning and review) |
| Data completion investigation | `gemini-3.8-flash` | `@cf/google/gemma-4-26b-a4b-it` (reasoning and review) |

The runtime resolves each model in this order: `secrets.<NAME>_MODEL`, then
`vars.<NAME>_MODEL`, then the documented default. The auditor lane reads
`CLOUDFLARE_AUDITOR_MODEL` before the shared `CLOUDFLARE_MODEL`, so reviewing
code with a reasoning-grade model does not force the coding seats onto it as
well.

## Kimi and DeepSeek model families

Kimi and DeepSeek remain requested model families for evaluation. Their direct
developer APIs are pay-as-you-go, so they are **not** configured as direct
provider fallbacks in this $0 fleet. They may be added to an agent only through
a separately verified hosting provider whose account/model quota is genuinely
free and cannot trigger paid overages. No direct Kimi or DeepSeek API keys are
required.

## Free-tier operating rules

- Free-tier access is model-, region-, and account-dependent; verify before
  enabling each exact model.
- Keep 15% quota headroom where measurable.
- On quota exhaustion, skip the provider until reset; never retry quota failures
  before reset.
- Never fall back to a paid endpoint.
- If all eligible free providers are exhausted or unavailable, pause and report
  the task as blocked rather than incur a charge.
- Missing credentials disable a provider; they must not trigger paid substitution.

## Separation of duties

- The coordinator dispatches and reports but cannot approve or merge its own work.
- Engineering agents modify assigned paths only.
- Evidence review is independent and read-only; it cannot approve or merge.
- E2E readiness cannot weaken evidence requirements or alter football-model
  weights without owner approval.
- Data validation preserves provider independence and never imputes missing
  observations.
- Data completion investigation writes evidence-linked candidates only. It
  cannot write canonical data, publish a patch, approve, or merge.

## Enforced runtime role map

All roster seats plus the separate auditor identity map to explicit `Role`
values in `openfooty_agents.contracts.role_contract`. The capability matrix is
fail-closed: the coordinator can dispatch but cannot publish, approve, or
merge; engineering can propose and publish scoped changes but cannot approve
or merge; evidence review prepares decision packets without approval authority;
only the auditor role can approve, and no agent role can merge or change the
control plane. Testing/recovery, E2E readiness, data validation, data
completion, and research/documentation each have explicit bounded capabilities
and provider preference orders.

These capability checks are policy primitives. They do not yet provision
separate operating-system identities, GitHub credentials, or isolated
processes. Production orchestration must enforce the role identity at every
tool boundary before live dispatch.

This roster describes intended routing only. It does not claim credentials are
configured, quotas are available, or live dispatch is active.
