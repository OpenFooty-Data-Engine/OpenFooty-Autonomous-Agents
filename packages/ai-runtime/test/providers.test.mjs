import assert from "node:assert/strict";
import { test } from "node:test";
import { loadModelFactory, providerNames, ProviderConfigurationError } from "../src/providers.mjs";

// The factory is injected so this file needs no AI SDK installed: it checks the
// endpoint map and the environment contract, not the SDK's HTTP stack.
function factoryFor(env) {
  const calls = [];
  const createProvider = (options) => ({
    chatModel: (model) => {
      calls.push({ options, model });
      return { provider: options.name, model };
    },
  });
  return { calls, load: () => loadModelFactory({ env, createProvider }) };
}

test("every supported provider is named once", () => {
  assert.deepEqual(providerNames(), ["workers-ai", "gemini", "nvidia", "ai-gateway", "openai-compatible"]);
});

test("workers-ai builds its account-scoped URL from the environment", async () => {
  const kit = factoryFor({ CLOUDFLARE_ACCOUNT_ID: "acct123", CLOUDFLARE_API_TOKEN: "tok" });
  const factory = await kit.load();
  const model = factory({ provider: "workers-ai", model: "@cf/google/gemma-4-26b-a4b-it" });
  assert.equal(kit.calls[0].options.baseURL, "https://api.cloudflare.com/client/v4/accounts/acct123/ai/v1");
  assert.equal(kit.calls[0].options.apiKey, "tok");
  assert.equal(model.model, "@cf/google/gemma-4-26b-a4b-it");
});

test("gemini uses the OpenAI-compatible surface of the Gemini API", async () => {
  const kit = factoryFor({ GEMINI_API_KEY: "g-key" });
  const factory = await kit.load();
  factory({ provider: "gemini", model: "gemini-3.5-flash-lite" });
  assert.equal(kit.calls[0].options.baseURL, "https://generativelanguage.googleapis.com/v1beta/openai/");
});

test("nvidia honours a pinned base URL", async () => {
  const kit = factoryFor({ NVIDIA_API_KEY: "n-key", NVIDIA_BASE_URL: "http://127.0.0.1:9/v1" });
  const factory = await kit.load();
  factory({ provider: "nvidia", model: "m" });
  assert.equal(kit.calls[0].options.baseURL, "http://127.0.0.1:9/v1");
});

test("ai-gateway needs only a base URL because the gateway is keyless", async () => {
  const kit = factoryFor({ AI_GATEWAY_BASE_URL: "http://127.0.0.1:4000/v1" });
  const factory = await kit.load();
  factory({ provider: "ai-gateway", model: "openai/gpt-oss-120b" });
  assert.equal(kit.calls[0].options.apiKey, undefined);
  assert.equal(kit.calls[0].options.baseURL, "http://127.0.0.1:4000/v1");
});

test("a missing variable is named in the failure so the fix is obvious", async () => {
  const kit = factoryFor({ CLOUDFLARE_ACCOUNT_ID: "acct123" });
  const factory = await kit.load();
  assert.throws(
    () => factory({ provider: "workers-ai", model: "m" }),
    (error) => {
      assert.ok(error instanceof ProviderConfigurationError);
      assert.match(error.message, /CLOUDFLARE_API_TOKEN/);
      assert.doesNotMatch(error.message, /CLOUDFLARE_ACCOUNT_ID/);
      return true;
    },
  );
});

test("an unknown provider is refused rather than guessed", async () => {
  const kit = factoryFor({});
  const factory = await kit.load();
  assert.throws(() => factory({ provider: "openrouter", model: "m" }), /unknown provider openrouter/);
});
