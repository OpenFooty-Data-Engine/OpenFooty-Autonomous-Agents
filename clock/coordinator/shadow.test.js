import assert from "node:assert/strict";
import test from "node:test";

import {
  DEFAULT_LEDGER_REPOSITORY,
  createEmptySnapshot,
} from "./ledger.js";
import { SANDBOX_REPOSITORY } from "./policy.js";
import {
  buildShadowLedgerObservation,
  observeShadowLedger,
} from "./shadow.js";

const PATH = "tests/test_agent_sandbox.py";
function task(id, repository, status = "queued", overrides = {}) {
  return {
    task_id: id,
    repository,
    title: "Task " + id,
    priority: 1,
    work_items: [{
      item_id: id + "-item",
      title: "Work " + id,
      paths: [PATH],
      acceptance_criteria: ["Tests pass"],
    }],
    acceptance_criteria: ["Acceptance criteria pass"],
    dependencies: [],
    status,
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
    ...overrides,
  };
}

test("shadow observer reports sandbox readiness without mutating or claiming tasks", () => {
  const snapshot = {
    tasks: [
      task("ready-1", SANDBOX_REPOSITORY),
      task("ready-2", SANDBOX_REPOSITORY),
      task("done", SANDBOX_REPOSITORY, "completed"),
      task("other-repo", DEFAULT_LEDGER_REPOSITORY),
    ],
    claims: [],
  };
  const before = JSON.stringify(snapshot);
  const result = buildShadowLedgerObservation(snapshot, {
    observedAt: "2026-12-11T00:00:00.000Z",
  });

  assert.equal(result.status, "observed");
  assert.equal(result.target_repository, SANDBOX_REPOSITORY);
  assert.equal(result.ledger_task_count, 4);
  assert.equal(result.sandbox_task_count, 3);
  assert.equal(result.sandbox_queued_count, 2);
  assert.equal(result.sandbox_completed_count, 1);
  assert.deepEqual(result.ready_task_ids, ["ready-1"]);
  assert.equal(Object.isFrozen(result), true);
  assert.equal(Object.isFrozen(result.ready_task_ids), true);
  assert.equal(JSON.stringify(snapshot), before);
});

test("shadow observer respects dependencies and running path locks", () => {
  const snapshot = {
    tasks: [
      task("completed-dependency", SANDBOX_REPOSITORY, "completed"),
      task("dependent-ready", SANDBOX_REPOSITORY, "queued", {
        dependencies: ["completed-dependency"],
      }),
      task("dependent-waiting", SANDBOX_REPOSITORY, "queued", {
        dependencies: ["missing-dependency"],
      }),
    ],
    claims: [],
  };
  const result = buildShadowLedgerObservation(snapshot, {
    observedAt: "2026-12-11T00:00:00.000Z",
  });
  assert.deepEqual(result.ready_task_ids, ["dependent-ready"]);
});

test("shadow observer fails closed on an invalid sandbox task path", () => {
  const invalid = task("unsafe", SANDBOX_REPOSITORY);
  invalid.work_items[0].paths = ["README.md"];
  assert.throws(() => buildShadowLedgerObservation({
    tasks: [invalid], claims: [],
  }, { observedAt: "2026-12-11T00:00:00.000Z" }), /sandbox_path_allowlist_violation/);
});

test("ledger observer performs one read and never writes", async () => {
  const snapshot = { tasks: [task("read-only", SANDBOX_REPOSITORY)], claims: [] };
  let reads = 0;
  let writes = 0;
  const store = {
    async load() {
      reads += 1;
      return { snapshot, blobSha: "ledger-blob-sha" };
    },
    async save() {
      writes += 1;
      throw new Error("shadow observer must never save");
    },
  };
  const result = await observeShadowLedger(store, "2026-12-11T00:00:00.000Z");
  assert.equal(result.ledger_blob_sha, "ledger-blob-sha");
  assert.deepEqual(result.ready_task_ids, ["read-only"]);
  assert.equal(reads, 1);
  assert.equal(writes, 0);
});

test("ledger observer rejects missing store or revision metadata", async () => {
  await assert.rejects(() => observeShadowLedger(null), /read-capable task ledger store/);
  await assert.rejects(() => observeShadowLedger({
    async load() { return { snapshot: createEmptySnapshot(), blobSha: "" }; },
  }), /omitted its blob revision/);
});
