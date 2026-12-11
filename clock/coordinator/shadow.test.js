import assert from "node:assert/strict";
import test from "node:test";

import { encodeSnapshot } from "./ledger.js";
import { readLedgerShadow } from "./shadow.js";

function fixtureSnapshot() {
  return {
    tasks: [{
      task_id: "shadow-observation-1",
      repository: "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox",
      title: "Shadow observation fixture",
      priority: 1,
      work_items: [{
        item_id: "item-1",
        title: "Inspect an allowed test file",
        paths: ["tests/test_agent_sandbox.py"],
        acceptance_criteria: ["Read-only fixture"],
      }],
      acceptance_criteria: ["No task mutation"],
      dependencies: [],
      status: "queued",
      owner: null,
      attempts: 0,
      max_attempts: 3,
      checkpoint: "",
      last_error: "",
      reconnaissance_sha: "",
      reconnaissance_base_sha: "",
      repair_of: null,
      role: "engineering",
      attempt_history: [],
    }],
    claims: [],
  };
}

function githubFileResponse(snapshot) {
  const encoded = btoa(encodeSnapshot(snapshot));
  return new Response(JSON.stringify({
    type: "file",
    encoding: "base64",
    content: encoded,
    sha: "a".repeat(40),
  }), { status: 200, headers: { "content-type": "application/json" } });
}

test("shadow reader is disabled without an explicit read token", async () => {
  let calls = 0;
  const result = await readLedgerShadow({ fetchImpl: async () => { calls += 1; } });
  assert.deepEqual(result, { status: "disabled", reason: "read_token_not_configured" });
  assert.equal(calls, 0);
});

test("shadow reader performs a fixed-path GET and returns only aggregate counts", async () => {
  let request;
  const result = await readLedgerShadow({
    token: "read-only-test-token",
    fetchImpl: async (url, init) => {
      request = { url: String(url), init };
      return githubFileResponse(fixtureSnapshot());
    },
  });
  assert.equal(request.init.method, "GET");
  assert.match(request.url, /OpenFooty-Autonomous-Agents\/contents\/state\/task-ledger\.json\?ref=agent-ledger$/);
  assert.equal(request.init.headers.Authorization, "Bearer read-only-test-token");
  assert.deepEqual(result, {
    status: "ok",
    schema_version: 1,
    task_count: 1,
    active_claim_count: 0,
    by_status: {
      queued: 1, running: 0, awaiting_review: 0, blocked: 0, completed: 0, failed: 0,
    },
  });
  assert.equal(Object.hasOwn(result, "tasks"), false);
});

test("shadow reader classifies rate limits without exposing response bodies", async () => {
  const result = await readLedgerShadow({
    token: "read-only-test-token",
    fetchImpl: async () => new Response("private provider response", {
      status: 403,
      headers: { "x-ratelimit-remaining": "0" },
    }),
  });
  assert.deepEqual(result, { status: "unavailable", reason: "rate_limited" });
  assert.equal(JSON.stringify(result).includes("private provider response"), false);
});

test("shadow reader rejects malformed ledger content without leaking payload", async () => {
  const result = await readLedgerShadow({
    token: "read-only-test-token",
    fetchImpl: async () => new Response(JSON.stringify({
      type: "file", encoding: "base64", content: btoa("{bad-json"),
    }), { status: 200 }),
  });
  assert.deepEqual(result, { status: "unavailable", reason: "ledger_schema_invalid" });
});

test("shadow reader never sends a write method", async () => {
  const methods = [];
  await readLedgerShadow({
    token: "read-only-test-token",
    fetchImpl: async (_url, init) => {
      methods.push(init.method);
      return new Response("not found", { status: 404 });
    },
  });
  assert.deepEqual(methods, ["GET"]);
});
