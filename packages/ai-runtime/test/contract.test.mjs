import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { classifyError, failure, FAILURE_KINDS, validateRequest } from "../src/contract.mjs";

test("failure kinds match the Python vocabulary exactly", () => {
  const source = readFileSync(
    new URL("../../../openfooty_agents/providers/routing.py", import.meta.url),
    "utf8",
  );
  const section = source.split("class FailureKind")[1].split("_QUOTA_TOKENS")[0];
  const pythonKinds = [...section.matchAll(/=\s*"([a-z_]+)"/g)].map((match) => match[1]).sort();
  assert.deepEqual([...FAILURE_KINDS].sort(), pythonKinds);
});

test("text mode needs provider, model and prompt", () => {
  const request = validateRequest({ provider: "gemini", model: "gemini-3.5-flash-lite", prompt: "hi" });
  assert.deepEqual(request, {
    provider: "gemini",
    model: "gemini-3.5-flash-lite",
    prompt: "hi",
    mode: "text",
  });
});

test("object mode without a schema is refused before anything is spent", () => {
  assert.throws(
    () => validateRequest({ provider: "gemini", model: "m", prompt: "hi", mode: "object" }),
    /object mode requires a JSON schema/,
  );
});

test("an unknown mode is refused", () => {
  assert.throws(() => validateRequest({ provider: "gemini", model: "m", prompt: "hi", mode: "chat" }), /mode must be one of/);
});

test("non-positive token limits are refused", () => {
  assert.throws(
    () => validateRequest({ provider: "gemini", model: "m", prompt: "hi", max_output_tokens: 0 }),
    /positive integer/,
  );
});

test("an unknown failure kind degrades to unknown rather than inventing a name", () => {
  assert.deepEqual(failure("made_up", "detail"), { ok: false, kind: "unknown", detail: "detail" });
});

test("transport codes decide before message text", () => {
  assert.equal(classifyError({ statusCode: 429, message: "timeout" }), "quota_exhausted");
  assert.equal(classifyError({ statusCode: 503, message: "quota" }), "transient");
  assert.equal(classifyError({ statusCode: 400, message: "blocked by safety policy" }), "refusal");
  assert.equal(classifyError({ statusCode: 401 }), "permission");
  assert.equal(classifyError({ statusCode: 404 }), "configuration");
});

test("message text is used only when no code decides", () => {
  assert.equal(classifyError(new Error("No object generated: schema mismatch")), "invalid_output");
  assert.equal(classifyError(new Error("rate limit reached")), "cooldown");
  assert.equal(classifyError(new Error("socket hang up")), "unknown");
});
