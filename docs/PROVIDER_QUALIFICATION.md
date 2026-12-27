# Provider qualification record

Every claim here comes from a workflow run, not from a vendor's free-tier label.
Re-run the matrix before trusting it: quotas and account access change.

Rule: a provider or model is usable only if a run below shows `"status": "success"`
for the capability its role needs. `skipped` and "not configured" are not passes.

## Platform connectivity

`controlled-live-provider-smoke.yml`, `mode=ping`, one bounded call each, synthetic
prompt, 2026-12-13.

| Provider | Result | Evidence | Note |
| --- | --- | --- | --- |
| gemini | pass | run 49083921944 | one earlier attempt failed `transient` (run 49083580146); it succeeded on retry |
| cloudflare | pass | run 49083750636 | |
| nvidia | pass | local adapter run, 2026-12-15 | run 49083770638 failed closed on the unset `NVIDIA_FREE_DATA_POLICY_CONFIRMED`; that attestation and the `NVIDIA_FREE_MODELS` allowlist are now set, see the NVIDIA sweep below |
| openrouter | blocked | run 49083806566 | HTTP 429 `transient`; no free-model quota available right now |
| runcrate | blocked | run 49083880067 | HTTP 503 `transient` |
| ai_gateway | blocked | run 49083901905 | `AI_GATEWAY_BASE_URL` and `AI_GATEWAY_MODEL` are unset |
| kilo | not dispatchable | — | the workflow offers no `kilo` choice, so it cannot be qualified this way |

Two of the seven platforms answer: **gemini** and **cloudflare**. That matches the
roster's existing behaviour, and it is now a measured fact rather than an assumption.

## NVIDIA model sweep (2026-12-15, local adapter run)

These are direct runs of the production adapter (`generate` plus
`generate_with_fallback`) against `https://integrate.api.nvidia.com/v1`, not
workflow runs. Each model was sent the real reviewer contract and the real
code-patch contract, and every reply was parsed by the production parsers.

Two adapter facts came out of the sweep and are now encoded in code:

- NIM accepts `response_format` but rejects a Gemini-style uppercase schema with
  `Failed to compile json grammar`, so the NVIDIA branch sends standard lowercase
  JSON Schema.
- Every candidate spends most of a small completion budget on reasoning and then
  returns an empty `content` field, so the NVIDIA branch reserves at least 4096
  output tokens.

| Model | Reviewer schema | Code patch | Routed to a seat |
| --- | --- | --- | --- |
| `nvidia/nemotron-3.5-super-vl-120b-a12b` | pass, 29.0s | pass, 26.4s | yes: evidence, review, validation, completion |
| `nvidia/nemotron-3-ultra-550b-a55b` | pass, 24.3s | pass, 46.9s | yes, after requalification: 4 of 4 passes in 3.5-6.9s with reasoning off |
| `thinkingmachines/inkling-2-mini` | pass, 43.6s | pass, 6.1s | yes: engineering, testing recovery |
| `moonshotai/kimi-k3.1-pro` | pass, 30.1s | pass, 35.8s | no; answered HTTP 503 on 3 of 6 live attempts, so it is recorded but not allowlisted |
| `thinkingmachines/inkling-2-small` | failed: no reply inside the 240s bound | pass, 23.7s | no, patch capability only |
| `minimaxai/minimax-m3.1-flash` | pass, 138.0s | pass, 146.1s | no, too slow for a bounded lane |
| `z-ai/glm-5.3-flash` | failed: no reply inside the 240s bound | pass, 226.3s | no, too slow for a bounded lane |
| `nvidia/nemotron-3.5-bolt-e4b` | failed: HTTP 400 `DEGRADED` | failed: HTTP 400 `DEGRADED` | no, endpoint cannot be invoked |

## NVIDIA second sweep (2026-12-15, local adapter run)

The same two contracts, re-run against the models the owner supplied afterwards.
Each model got the reviewer contract through `generate_with_fallback`, and a plain
text chat request, and a vision request carrying a local PNG as a data URL.

| Model | Reviewer schema | Text chat | Image input | Recorded as |
| --- | --- | --- | --- | --- |
| `stepfun-ai/step-5-preview` | pass on a short probe, then empty content on a real prompt | pass, 20.9s | no reply inside 240s | `unavailable_invalid_output` |
| `nvidia/nemotron-3.5-super-vl-120b-a12b` | pass, 11.0s | pass, 3.9s | no reply inside 240s | already routable, confirmed again |
| `minimaxai/minimax-m3.1-flash` | pass, 88.4s | pass, 57.0s | no reply inside 240s | `verified_live_slow`, unchanged |
| `moonshotai/kimi-k3.1-pro` | pass 35.3s, then `transient` | pass, 18.1s | no reply inside 240s | `unavailable_capacity_flakes`, unchanged |
| `z-ai/glm-5.3-flash` | not reached | no reply inside 240s | not reached | `verified_live_slow_patch`, unchanged |
| `nvidia/nemotron-3.5-bolt-e4b` | not reached | HTTP 400 `DEGRADED function cannot be invoked` | not reached | `unavailable_endpoint_degraded`, unchanged |
| `poolside/laguna-xs-2.1` | invalid JSON after 138s | no reply inside 240s | yes, after requalification: 4 of 4 passes in 2.2-6.4s | `verified_live_2026_12_15` |

Two results matter beyond the table.

**A short probe flatters a reasoning model, so the sweep now runs the real prompt.**
`stepfun-ai/step-5-preview` passed the synthetic reviewer contract twice, and it was
registered on that basis. Rebuilding the exact prompt the auditor sends for a real
two-file pull request (9,515 characters) changed the answer: it spent all 4096 output
tokens on reasoning and returned an empty `content` field after 130.4s. That is the
same failure the production dispatch reported as `nvidia_invalid_output`, so the model
is recorded as unavailable rather than routable. The same prompt is what every figure
below was re-measured with.

**Reasoning was eating the review budget, and the adapter now turns it off.** On that
real prompt, `nvidia/nemotron-3.5-super-vl-120b-a12b` returned 4096 reasoning tokens
and no content at `max_tokens=4096`, and valid JSON only at 8192 in 50.2s. The same
model with `http_adapters.NVIDIA_NO_THINKING`, a constant holding
`chat_template_kwargs: {"enable_thinking": false}`, returned a schema-valid review
in 1.9s with zero reasoning tokens. The NVIDIA JSON path now sends that flag:
the auditor's fallback lane went from `nvidia_invalid_output` to a passing review in
2.9s and 4.5s on the same prompt. Models that ignore the flag are unaffected, which
`thinkingmachines/inkling-2-mini` demonstrates: it still spends its budget on
reasoning, so it reaches a schema-valid review in 43.6s rather than seconds and
its seats are engineering-first.

**No vision lane exists on this account yet.** Every model given an image — including
the two whose family name says vision — accepted the request and then never answered
inside 240s, with a hosted image URL and with a local data URL, streaming and
non-streaming. The adapter has no image path today, and this is why one was not
added: the endpoints accept the shape and hang. Until an image request returns, the
reviewer lane is text only, and an evidence task that arrives as a screenshot stays
unreadable rather than being silently guessed at.

The first sweep recorded an image text extraction pass of 1.4s for
`nvidia/nemotron-3.5-super-vl-120b-a12b` and gave it the `vision` and `ocr_evidence`
roles on that basis. That result is superseded: it cannot be reproduced on any of the
five models tried afterwards, so the two roles are withdrawn from the roster until an
image request answers again. A capability that worked once and cannot be repeated is
not a capability the router can rely on.

**`pplx-decider-v1.3` answers, but not as a reviewer.** `POST /v1/decisions` with a
harmless state returned HTTP 200 in 40.1s and a calibrated probability
(`safe_to_run: 0.989`), so `noul` is a real question type. The same call against a
destructive `delete_rows` scenario returned HTTP 503
`content safety screening is temporarily unavailable`. It is a second opinion, not an
authorisation: the deterministic permission rules stay authoritative, and nothing in
this repository should treat its score as consent.

**Two models recorded as endpoint timeouts were not out of capacity.** With reasoning
switched off, `nvidia/nemotron-3-ultra-550b-a55b` and `poolside/laguna-xs-2.1` both pass
the real review prompt four times out of four, in 3.5s, 4.1s, 4.9s and 6.9s, and in
2.2s, 2.3s, 6.0s and 6.4s. Laguna is a Poolside model, but it is served through the
NVIDIA-hosted endpoint, so it is reached by the same `nvidia` provider path and the same
`enable_thinking` switch as the Nemotron models. The earlier timeout record came from
the same budget problem seen on Super VL: a model that thinks until the budget runs
out looks exactly like a model that never answers. The second-sweep table keeps
those failing measurements rather than overwriting them, because the record of what
the prompt did without the switch is why this section exists; the requalification
column and the roster status are what the router reads. The lesson generalises — before
recording a timeout, check whether the reply was reasoning rather than silence, because
a timeout record is otherwise permanent and wrong.

The `reasoning` seat on both models names an agent role, not a request mode. The
switch rides only on JSON calls, so the seat says what the model is asked to do,
never how much it is allowed to think.

`NVIDIA_FREE_MODELS`, a repository variable rather than a file, lists the four routable
models: Super VL, Nemotron 3 Ultra 550B, Inkling 2 Mini, and Laguna XS 2.1. Step 5
Preview was allowlisted briefly and then removed: the nightly matrix scores it as
qualified because the probe prompt is short, while the roster records that it returns
empty content on a real review prompt. A model that only passes the probe would make
the matrix report a capability the router cannot use. The slower and unavailable models
are recorded in `config/agent_roster.json` with the measured reason, so a future sweep
can re-test them without re-deriving why they are out.

The provider is last in every roster seat list and third in the shared free-gateway
tail, after the verified Gemini and Cloudflare routes. NVIDIA is never part of
`_HIGH_RISK_LANES`, so it cannot stand in for either lane of a two-lane high-risk
review.

## Model capability

A provider that answers a ping is not a provider that can produce a constrained
response. These runs send the real schema and validate with the production parser.

| Model | Capability | Result | Evidence |
| --- | --- | --- | --- |
| `@cf/google/gemma-4-26b-a4b-it` | reviewer JSON schema | pass | run 49037910906 |
| `@cf/google/gemma-4-26b-a4b-it` | two-lane high-risk review | pass | PR #601 attestation |
| `gemini-3.6-flash` | two-lane high-risk review | pass | PR #601 attestation |
| `gemini-3.8-flash` | reviewer lane | pass | PR #597 review |
| `gemini-3.8-flash` | engineering patch | 4/4 | runs 49084628539, 49085425649, 49085493449, 49085562917 |
| `@cf/google/gemma-4-26b-a4b-it` | engineering patch | 3/3 | runs 49086408919, 49086440045, 49086470392 |
| `@cf/zai-org/glm-4.7-flash` | engineering patch | 3/3 | runs 49086507635, 49086541028, 49086558989 |
| `@cf/google/gemma-4-26b-a4b-it` | correction patch | 2/3 | runs 49085365920, 49085395648, 49085334955 |

Those engineering and correction rows count parsed proposals, not working patches.
The smoke step now builds the fixture in a temporary directory, proves the trusted
test fails before the patch, applies the diff, and runs the test again. A model
counts as qualified only when all three hold: the fixture failed beforehand, the
patch applied, and the test passed afterwards. A reply that parses but does not
apply is now reported as `unqualified` and fails the job, so the pass rate means
finished patches rather than well-formed text.

`round_trip` mode closes the gap that a single round leaves. It drives
engineering → review → correction → tests → re-review against that fixture with
real provider calls, and scores four things separately: the patch applied, the
trusted tests passed, the reviewer rejected a deliberately broken diff, and the
final review was clean. `qualified` requires all four, because a loop that cannot
spot a planted defect has not reviewed anything. The apply-and-test stages use
the production `prepare_patch_in_checkout` and `run_trusted_tests_on_prepared_checkout`
code, so the benchmark fails the way execution would.

The fixture is deliberately small: one planted defect in `sample/ratio.py`, two
trusted tests, `git apply` for applicability. That is enough to separate "wrote a
working diff" from "wrote something that looks like one". It does not measure
multi-round behaviour; the offline lifecycle test covers that flow.

### The prompt was the bottleneck, not the model

The first pass sent a short prompt and every Cloudflare model failed: Gemma 1/3 on
engineering, GLM 0/3. The replies were valid JSON with a `patch` string that lacked
`diff --git`/`---`/`+++` headers, or a `tests` array holding non-string items.

Naming the literal header lines and the test-list shape changed the result to 3/3 and
3/3 without touching the models. So the "weak model" reading was wrong; the contract
was underspecified. Production now carries the same wording, and
`tests/test_code_patch_agent.py` fails if it is removed.

A format failure and a reasoning failure look identical in the logs. Report the shape
of the rejected reply (type names only, never content) so the two can be told apart.

The Gemini-hosted Gemma models (`gemma-4-31b-it`, `gemma-4-26b-a4b-it` via the Gemini
API) stay out of `TASK_MODEL_ORDER["evidence_review"]`: they reject the response
schema with HTTP 400. The Cloudflare-hosted copy of the same family accepts it. Same
weights, different API surface, different answer, so the model id alone is not the
qualification.

## Allocation

The roster is authoritative. `openfooty_agents/providers/model_allocation.py` derives
the per-role model order from it and refuses any model that is not on the provider's
`$0` allowlist, so two roles can now use two different Cloudflare models even though
the adapter has one `CLOUDFLARE_MODEL` variable.

| Role | Primary | Fallback | Why |
| --- | --- | --- | --- |
| auditor | cloudflare `@cf/google/gemma-4-26b-a4b-it` | gemini `gemini-3.6-flash` | review must not run on the model that writes the code |
| evidence_review | cloudflare `@cf/google/gemma-4-26b-a4b-it` | gemini `gemini-3.8-flash` | same lane, different seat |
| engineering | gemini `gemini-3.8-flash` | cloudflare `@cf/zai-org/glm-4.7-flash` | both clean on patches; Gemini's quota, not its quality, is the limit |
| engineering2 | gemini `gemini-3.8-flash` | cloudflare `@cf/zai-org/glm-4.7-flash`, `gemini-3.6-flash` | a second opinion that is not the same call |
| testing_recovery | cloudflare `@cf/zai-org/glm-4.7-flash` | gemini `gemini-3.8-flash` | cheap, fast, tool-oriented |
| data_validation | cloudflare `@cf/google/gemma-4-26b-a4b-it` | gemini `gemini-3.8-flash` | reasoning over structured data |

The auditor's Gemini fallback is deliberately `gemini-3.6-flash`, not the
`gemini-3.8-flash` that engineering writes with. When the Cloudflare lane is down the
review still must not be performed by the author's model.

## One source of truth

`CLOUDFLARE_AUDITOR_MODEL` in `independent-review-dispatch.yml` existed to give the
auditor a different Cloudflare model from engineering. The roster now does that, and
the auditor path passes the roster's choice as an explicit override, so the roster
wins over that variable. Changing the auditor model means changing the roster, which
is validated against the `$0` allowlist and covered by tests. The variable still sets
the base provider config; it no longer decides the auditor's model.

## Quota reality

Free-tier quota, not code, is what stops reviews:

- `gemini-3.8-flash` reaches its daily cap on most working days; the router walks
  `TASK_MODEL_ORDER["evidence_review"]` down to `gemini-3.6-flash`.
- When every Gemini candidate is cooling the dispatch reports
  `auditor_provider_unavailable_gemini_cooldown` and retries next cycle. It does not
  degrade a high-risk review to one provider.
- Cloudflare's 10,000 Neurons/day is shared across models, so a Gemma-primary auditor
  spends the same daily allowance that engineering fallbacks draw on. Watch it if
  review volume rises.
