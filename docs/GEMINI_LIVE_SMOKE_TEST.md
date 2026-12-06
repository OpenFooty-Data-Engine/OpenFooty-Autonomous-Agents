# Controlled Gemini Live API smoke test

The manual workflow at
`.github/workflows/controlled-gemini-live-smoke.yml` tests one selected
Gemini Live model through the dedicated Live API adapter. It makes exactly one
short text-in/text-out session, has a 30-second request timeout, does not print
the response content, does not create or modify repository files, and has no
provider fallback.

## Before running

1. Confirm the Gemini API project is on the eligible Standard free tier.
2. Confirm paid overages/billing cannot be triggered by this test.
3. Set the `GEMINI_API_KEY` Actions secret.
4. Set `GEMINI_ZERO_COST_CONFIRMED=true` as an Actions secret.
5. Set the `GEMINI_FREE_MODELS` Actions variable to include only model IDs
   actually enabled for that project. The supported Live IDs are `gemini-4-live`,
   `gemini-3.8-live-extended-thinking`, and `gemini-3.8-live`.

Then open Actions → Controlled Gemini Live API Smoke Test → Run workflow,
select one model, and explicitly confirm the free-tier/no-overage condition.

A successful smoke test proves that the selected model can serve one Live API
request with the configured project at that time. It does not establish unlimited throughput or guaranteed capacity. Google
currently lists Gemini 4 Live at 65,000 tokens per minute on the free tier,
with RPM and daily-request limits not set in its table. Rate-limit exhaustion
must pause the selected model;
the workflow never switches to a paid model.

No new API key is needed beyond the existing `GEMINI_API_KEY`.
