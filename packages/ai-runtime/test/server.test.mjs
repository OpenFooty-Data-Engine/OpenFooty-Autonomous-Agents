import assert from "node:assert/strict";
import net from "node:net";
import { test } from "node:test";
import { createSidecar } from "../src/server.mjs";

const TOKEN = "test-token-0123456789";
const MODEL = "gemini:gemini-3.5-flash-lite";

// The HTTP contract is what this file proves; the AI SDK call path is proved in
// generate.test.mjs against the real SDK, so the transport tests inject a stub.
const sdk = {
  generateText: async ({ prompt }) => ({
    text: `echo:${prompt}`,
    totalUsage: { inputTokens: 3, outputTokens: 2, totalTokens: 5 },
  }),
};

async function withSidecar(options, run) {
  const server = createSidecar({ token: TOKEN, allowedModels: [MODEL], zeroCostConfirmed: true, modelFactory: () => "model", sdk, ...options });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  try {
    await run(base);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

const request = (body, headers = { authorization: `Bearer ${TOKEN}` }) =>
  ({ method: "POST", headers: { "content-type": "application/json", ...headers }, body: JSON.stringify(body) });

const valid = { provider: "gemini", model: "gemini-3.5-flash-lite", prompt: "hi" };

test("health answers without a token so a supervisor can probe liveness", async () => {
  await withSidecar({}, async (base) => {
    const response = await fetch(`${base}/health`);
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), { ok: true });
  });
});

test("a request without the bearer token is refused before any work", async () => {
  await withSidecar({}, async (base) => {
    const response = await fetch(`${base}/v1/generate`, request(valid, {}));
    assert.equal(response.status, 401);
    assert.equal((await response.json()).kind, "permission");
  });
});

test("an unconfirmed zero-cost flag refuses every attempt", async () => {
  await withSidecar({ zeroCostConfirmed: false }, async (base) => {
    const response = await fetch(`${base}/v1/generate`, request(valid));
    assert.equal(response.status, 403);
    const body = await response.json();
    assert.equal(body.kind, "configuration");
    assert.match(body.detail, /ZERO_COST_CONFIRMED/);
  });
});

test("a model outside the allowlist is refused rather than run", async () => {
  await withSidecar({}, async (base) => {
    const response = await fetch(`${base}/v1/generate`, request({ ...valid, model: "gemini-9-pro" }));
    assert.equal(response.status, 400);
    assert.match((await response.json()).detail, /not in AI_SDK_ALLOWED_MODELS/);
  });
});

test("an incomplete request is refused with the contract reason", async () => {
  await withSidecar({}, async (base) => {
    const response = await fetch(`${base}/v1/generate`, request({ provider: "gemini", model: "gemini-3.5-flash-lite" }));
    assert.equal(response.status, 400);
    assert.match((await response.json()).detail, /prompt/);
  });
});

test("a body that is not JSON is refused", async () => {
  await withSidecar({}, async (base) => {
    const response = await fetch(`${base}/v1/generate`, {
      method: "POST",
      headers: { authorization: `Bearer ${TOKEN}` },
      body: "not json",
    });
    assert.equal(response.status, 400);
  });
});

test("the happy path returns text and usage for the caller to record", async () => {
  await withSidecar({}, async (base) => {
    const response = await fetch(`${base}/v1/generate`, request(valid));
    assert.equal(response.status, 200);
    const body = await response.json();
    assert.equal(body.ok, true);
    assert.equal(body.text, "echo:hi");
    assert.deepEqual(body.usage, { input_tokens: 3, output_tokens: 2, total_tokens: 5 });
    assert.equal(body.provider, "gemini");
  });
});

test("unknown routes are refused without echoing the path back", async () => {
  await withSidecar({}, async (base) => {
    const response = await fetch(`${base}/v1/../secrets`);
    assert.equal(response.status, 404);
    assert.equal((await response.json()).kind, "configuration");
  });
});

test("a short token is rejected at construction, not at request time", () => {
  assert.throws(() => createSidecar({ token: "short" }), /at least 16 characters/);
});

test("a malformed request target is refused instead of throwing", async () => {
  await withSidecar({}, async (base) => {
    const { port } = new URL(base);
    const reply = await new Promise((resolve, reject) => {
      const socket = net.connect(Number(port), "127.0.0.1", () => {
        socket.write("GET http:// HTTP/1.1\r\nhost: 127.0.0.1\r\nconnection: close\r\n\r\n");
      });
      let data = "";
      socket.on("data", (chunk) => { data += chunk.toString(); });
      socket.on("end", () => resolve(data));
      socket.on("error", reject);
    });
    assert.match(reply, /^HTTP\/1\.1 400/);
  });
});

test("a token that differs only in its last character is still refused", async () => {
  await withSidecar({}, async (base) => {
    const almost = `${TOKEN.slice(0, -1)}${TOKEN.endsWith("9") ? "8" : "9"}`;
    const response = await fetch(`${base}/v1/generate`, request(valid, { authorization: `Bearer ${almost}` }));
    assert.equal(response.status, 401);
  });
});
