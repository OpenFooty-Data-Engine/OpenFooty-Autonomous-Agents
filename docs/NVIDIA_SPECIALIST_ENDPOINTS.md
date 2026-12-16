# NVIDIA specialist endpoints

The chat lanes are qualified in `PROVIDER_QUALIFICATION.md`. These five services
are not chat models: each has its own request contract, so each was probed on its
own terms with the single account key, on 2026-12-15.

| Service | Endpoint | Result | Latency |
| --- | --- | --- | --- |
| Decider | `POST /v1/decisions` | 200, usable | 15.8s - 40.1s |
| Kumo Relational | `POST /v1/structured-data/nvidia/kumo-relational/predictions` | 200, usable | 0.2s |
| cuOpt | `POST /v1/nvidia/cuopt` (on `optimize.api.nvidia.com`) | 200, usable | 1.0s |
| Nemotron OCR v2 | `POST /v1/cv/nvidia/nemotron-ocr-v2` (on `ai.api.nvidia.com`) | timeout, twice | none inside 300s |
| GLiNER2 PII | `POST /v1/chat/completions`, `fastino/gliner2-pii` | timeout, twice | none inside 300s |

## The two that never answered

Both accepted the request and then returned nothing: 90s on the first attempt and
300s on the second. That is the same shape as the vision models already recorded
in `PROVIDER_QUALIFICATION.md`, where an image is accepted and the reply never
arrives. An endpoint that validates a request and then stalls cannot be retried
into usefulness, so neither is wired to anything.

The PII model is worth re-probing if it ever answers: redacting sensitive text
before a diagnostic is written is a real gap. It is not wired on the hope that it
does.

## What is wired, and what is not

**Decider is wired, advisory, and off by default.** It is `perplexity-ai/pplx-decider-v1.3`, and `nvidia_decisions.assess`
asks one question - whether a merge is safe to run without a human approving it -
and returns a verdict, not an authorisation. The auditor consults it only when a
high-risk change has already been approved by both model lanes, and only an
`unsafe` reading changes anything: the approval is withheld and the review body
says why. A missing attestation, an absent key, a timeout or an unreadable reply
all read as `unknown`, which leaves the deterministic outcome alone. The band
between `unsafe` and `safe` is wide on purpose, so an unsure model moves nothing.

Measured through the module on the same day:

```
destructive merge (48,210 rows, no backup)   unsafe   p=0.005   15.8s
documentation-only merge                     safe     p=0.991   22.0s
```

To enable it, set `NVIDIA_DECIDER_ENABLED=true` alongside the attestations the
chat lanes already require (`NVIDIA_ZERO_COST_CONFIRMED`,
`NVIDIA_FREE_MODELS` listing `perplexity-ai/pplx-decider-v1.3` (an empty list refuses it, as it
refuses every chat model),
`NVIDIA_FREE_DATA_POLICY_CONFIRMED`, `NVIDIA_API_KEY`). With the flag unset the
module is never called, which a test pins. `NVIDIA_DECIDER_TIMEOUT_SECONDS`
overrides the 60s budget within 1-120s; anything else falls back to the default,
because `urlopen` reads a missing timeout as "wait forever" and a gate must not.

**Kumo is not wired.** It predicts from relational tables, and the caller it
would serve is the prediction application, not this orchestrator. Wiring it here
would put a football model in a repository that merges pull requests.

**cuOpt is not wired.** It solves vehicle routing, and nothing here routes
vehicles. It answers in 1.0s when the request carries `vehicle_types` and one
cost matrix per type; without both it returns a 400 that names the missing field,
which is how the shape above was found.

A timeout also puts the decider on a 15 minute cooldown for the rest of the
process (`COOLDOWN_SECONDS`). One cycle can review several high-risk pull requests,
and asking an endpoint that just timed out buys nothing while costing another budget
each time. A skipped call reads as `cooling down after a timeout`.
