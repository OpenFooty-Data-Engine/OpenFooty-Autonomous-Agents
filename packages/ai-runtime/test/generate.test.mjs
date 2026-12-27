import assert from "node:assert/strict";
import { test } from "node:test";
import { generateOnce } from "../src/generate.mjs";

async function sdkTestKit() {
  try {
    const [{ MockLanguageModelV3 }, sdk] = await Promise.all([
      import("ai/test"),
      import("ai"),
    ]);
    return { MockLanguageModelV3, sdk };
  } catch {
    return null;
  }
}

function textModel(MockLanguageModelV3, { text = "answer", finishReason = "stop" } = {}) {
  // AI SDK 7 models report finish reasons as { unified, raw }, not as a bare string.
  return new MockLanguageModelV3({
    doGenerate: async () => ({
      content: [{ type: "text", text }],
      finishReason: { unified: finishReason, raw: finishReason },
      usage: { inputTokens: { total: 11 }, outputTokens: { total: 7 } },
      warnings: [],
    }),
  });
}

test("a text attempt returns the text and the usage the caller must record", async (t) => {
  const kit = await sdkTestKit();
  if (!kit) return t.skip("ai is not installed in this environment");
  const reply = await generateOnce(
    { provider: "gemini", model: "gemini-3.5-flash-lite", prompt: "hi", mode: "text" },
    { modelFactory: () => textModel(kit.MockLanguageModelV3), sdk: kit.sdk },
  );
  assert.equal(reply.ok, true);
  assert.equal(reply.text, "answer");
  assert.deepEqual(reply.usage, { input_tokens: 11, output_tokens: 7, total_tokens: 18 });
  assert.equal(reply.provider, "gemini");
});

test("an object attempt returns the parsed object, not a string to parse later", async (t) => {
  const kit = await sdkTestKit();
  if (!kit) return t.skip("ai is not installed in this environment");
  const model = new kit.MockLanguageModelV3({
    doGenerate: async () => ({
      content: [{ type: "text", text: JSON.stringify({ decision: "approved", reasons: [] }) }],
      finishReason: { unified: "stop", raw: "stop" },
      usage: { inputTokens: { total: 20 }, outputTokens: { total: 9 } },
      warnings: [],
    }),
  });
  const reply = await generateOnce(
    {
      provider: "workers-ai",
      model: "@cf/google/gemma-4-26b-a4b-it",
      prompt: "review this",
      mode: "object",
      schema: {
        type: "object",
        properties: { decision: { type: "string" }, reasons: { type: "array", items: { type: "string" } } },
        required: ["decision", "reasons"],
      },
    },
    { modelFactory: () => model, sdk: kit.sdk },
  );
  assert.equal(reply.ok, true);
  assert.deepEqual(reply.value, { decision: "approved", reasons: [] });
});

test("a provider refusal is reported as a refusal, not as a transport fault", async (t) => {
  const kit = await sdkTestKit();
  if (!kit) return t.skip("ai is not installed in this environment");
  const reply = await generateOnce(
    { provider: "gemini", model: "m", prompt: "hi", mode: "text" },
    {
      modelFactory: () => textModel(kit.MockLanguageModelV3, { finishReason: "content-filter", text: "" }),
      sdk: kit.sdk,
    },
  );
  assert.equal(reply.ok, false);
  assert.equal(reply.kind, "refusal");
});

test("a missing model factory is a configuration fault and never reaches the network", async () => {
  const reply = await generateOnce({ provider: "gemini", model: "m", prompt: "hi", mode: "text" }, {});
  assert.equal(reply.ok, false);
  assert.equal(reply.kind, "configuration");
});

test("a factory that refuses the provider surfaces its message verbatim", async () => {
  const reply = await generateOnce(
    { provider: "nvidia", model: "m", prompt: "hi", mode: "text" },
    {
      sdk: {},
      modelFactory: () => {
        throw new Error("nvidia is missing NVIDIA_API_KEY");
      },
    },
  );
  assert.equal(reply.kind, "configuration");
  assert.match(reply.detail, /NVIDIA_API_KEY/);
});
