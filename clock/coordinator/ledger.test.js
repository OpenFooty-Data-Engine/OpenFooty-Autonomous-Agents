import assert from "node:assert/strict";
import test from "node:test";

import {
  DEFAULT_LEDGER_BRANCH,
  DEFAULT_LEDGER_PATH,
  DEFAULT_LEDGER_REPOSITORY,
  GitHubContentsLedgerStore,
  LedgerConflictError,
  LedgerRateLimitError,
  LedgerStoreError,
  assertCurrentReconnaissance,
  assertExecutionBase,
  claimTask,
  checkpointClaim,
  createEmptySnapshot,
  decodeSnapshot,
  encodeSnapshot,
  finishTask,
  mutateSnapshot,
  recoverExpiredClaims,
  renewClaim,
  validateSnapshot,
} from "./ledger.js";

const NOW = new Date("2026-12-11T09:00:00.000Z");
const SCAN = "a".repeat(64);
const BASE = "b".repeat(40);
const REPOSITORY = "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox";
const PATH = "tests/test_agent_sandbox.py";

function makeTask(id = "task-1", overrides = {}) {
  return {
    task_id: id,
    repository: REPOSITORY,
    title: "Task " + id,
    priority: 1,
    work_items: [{
      item_id: id + "-item", title: "Work " + id, paths: [PATH],
      acceptance_criteria: ["Focused tests pass"],
    }],
    acceptance_criteria: ["Acceptance criteria pass"],
    dependencies: [],
    status: "queued",
    owner: null,
    attempts: 0,
    max_attempts: 3,
    checkpoint: "",
    last_error: "",
    reconnaissance_sha: SCAN,
    reconnaissance_base_sha: BASE,
    repair_of: null,
    role: "engineering",
    attempt_history: [],
    repair_pull_request: null,
    repair_branch: "",
    repair_head_sha: "",
    repair_pr_base_sha: "",
    ...overrides,
  };
}

function b64(text) {
  const bytes = new TextEncoder().encode(text);
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}
function response(status, body, headers = {}) {
  return new Response(body === undefined ? null : JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });
}

class MemoryCasStore {
  constructor(snapshot = createEmptySnapshot()) {
    this.snapshot = snapshot;
    this.blobSha = "rev-0";
    this.loadBarrier = null;
    this.loadCount = 0;
  }
  async load() {
    if (this.loadBarrier) {
      this.loadCount += 1;
      if (this.loadCount === 2) this.loadBarrier.release();
      await this.loadBarrier.promise;
      if (this.loadCount >= 2) this.loadBarrier = null;
    }
    return { snapshot: structuredClone(this.snapshot), blobSha: this.blobSha, commitSha: null };
  }
  async save(snapshot, expectedBlobSha) {
    if (expectedBlobSha !== this.blobSha) throw new LedgerConflictError();
    this.snapshot = structuredClone(snapshot);
    this.blobSha = "rev-" + (Number(this.blobSha.slice(4)) + 1);
    return { snapshot: structuredClone(snapshot), blobSha: this.blobSha, commitSha: null };
  }
  synchronizeNextTwoLoads() {
    let release;
    const promise = new Promise((resolve) => { release = resolve; });
    this.loadBarrier = { promise, release };
    this.loadCount = 0;
  }
}

test("serializes and decodes the Python v1 task-ledger shape deterministically", () => {
  const snapshot = { tasks: [makeTask()], claims: [] };
  const encoded = encodeSnapshot(snapshot);
  const decoded = decodeSnapshot(encoded);
  assert.deepEqual(decoded, snapshot);
  assert.equal(encodeSnapshot(decoded), encoded);
  assert.equal(JSON.parse(encoded).version, 1);
  const unicode = encodeSnapshot({ tasks: [makeTask("unicode", { title: "Café ⚽" })], claims: [] });
  assert.match(unicode, /Caf\\u00e9 \\u26bd/);
  assert.deepEqual(Object.keys(JSON.parse(encoded).tasks[0]).sort(), [
    "acceptance_criteria", "attempt_history", "attempts", "checkpoint", "dependencies",
    "last_error", "max_attempts", "owner", "priority", "reconnaissance_base_sha",
    "reconnaissance_sha", "repair_of", "repository", "role", "status", "task_id",
    "title", "work_items", "repair_pull_request", "repair_branch",
    "repair_head_sha", "repair_pr_base_sha",
  ].sort());
});

test("in-place repair PR identity survives Python-compatible ledger round-trip", () => {
  const repair = makeTask("repair-42", {
    role: "engineering2",
    repair_of: "original-task",
    repair_pull_request: 42,
    repair_branch: "agent/feature-branch",
    repair_head_sha: "d".repeat(40),
    repair_pr_base_sha: "b".repeat(40),
  });
  const decoded = decodeSnapshot(encodeSnapshot({ tasks: [repair], claims: [] }));
  assert.deepEqual(decoded.tasks[0], repair);
  assert.equal(encodeSnapshot(decoded), encodeSnapshot({ tasks: [repair], claims: [] }));
});

test("in-place repair metadata must be complete, exact and assigned to Engineering 2", () => {
  assert.throws(() => validateSnapshot({
    tasks: [makeTask("partial", {
      role: "engineering2", repair_of: "original-task", repair_pull_request: 42,
    })],
    claims: [],
  }), /requires the PR number/);
  assert.throws(() => validateSnapshot({
    tasks: [makeTask("wrong-role", {
      repair_of: "original-task", repair_pull_request: 42,
      repair_branch: "agent/feature-branch",
      repair_head_sha: "d".repeat(40), repair_pr_base_sha: "b".repeat(40),
    })],
    claims: [],
  }), /restricted to Engineering 2/);
  assert.throws(() => validateSnapshot({
    tasks: [makeTask("unsafe-branch", {
      role: "engineering2", repair_of: "original-task", repair_pull_request: 42,
      repair_branch: "../main",
      repair_head_sha: "d".repeat(40), repair_pr_base_sha: "b".repeat(40),
    })],
    claims: [],
  }), /branch name is invalid/);
});

test("rejects malformed snapshots, duplicate IDs, invalid roles and unbound running tasks", () => {
  assert.throws(() => decodeSnapshot("{broken"), /Ledger JSON is invalid/);
  assert.throws(() => decodeSnapshot('{"version":2,"tasks":[],"claims":[]}'), /Unsupported/);
  assert.throws(() => validateSnapshot({ tasks: [makeTask(), makeTask()], claims: [] }), /unique/);
  assert.throws(() => validateSnapshot({ tasks: [makeTask("bad-role", { role: "auditor" })], claims: [] }), /non-auditor/);
  assert.throws(() => validateSnapshot({ tasks: [makeTask("null-role", { role: null })], claims: [] }), /non-auditor/);
  assert.throws(() => validateSnapshot({ tasks: [makeTask("unscanned", { status: "running", reconnaissance_sha: "", reconnaissance_base_sha: "" })], claims: [] }), /reconnaissance/);
});

test("claim, checkpoint, renew and finish preserve lease ownership", () => {
  let snapshot = { tasks: [makeTask()], claims: [] };
  snapshot = claimTask(snapshot, "task-1", "worker-A", NOW, 60);
  assert.equal(snapshot.tasks[0].status, "running");
  assert.equal(snapshot.claims[0].owner, "worker-A");
  assert.equal(snapshot.claims[0].claimed_at, "2026-12-11T09:00:00+00:00");
  snapshot = checkpointClaim(snapshot, "task-1", "worker-A", "verified checkpoint", new Date(NOW.getTime() + 5_000));
  assert.equal(snapshot.tasks[0].checkpoint, "verified checkpoint");
  snapshot = renewClaim(snapshot, "task-1", "worker-A", new Date(NOW.getTime() + 10_000), 120);
  assert.equal(Date.parse(snapshot.claims[0].expires_at), NOW.getTime() + 130_000);
  snapshot = finishTask(snapshot, "task-1", "worker-A", new Date(NOW.getTime() + 20_000), true);
  assert.equal(snapshot.tasks[0].status, "completed");
  assert.equal(snapshot.tasks[0].owner, null);
  assert.deepEqual(snapshot.claims, []);
});

test("active path locks prevent a second worker claiming overlapping work", () => {
  let snapshot = { tasks: [makeTask("first"), makeTask("second")], claims: [] };
  snapshot = claimTask(snapshot, "first", "worker-A", NOW, 60);
  assert.throws(() => claimTask(snapshot, "second", "worker-B", new Date(NOW.getTime() + 1_000), 60), /paths conflict/);
});

test("expired leases recover once and consume exactly one bounded attempt", () => {
  let snapshot = claimTask({ tasks: [makeTask()], claims: [] }, "task-1", "worker-A", NOW, 10);
  const expiredAt = new Date(NOW.getTime() + 10_001);
  snapshot = recoverExpiredClaims(snapshot, expiredAt);
  assert.equal(snapshot.tasks[0].status, "queued");
  assert.equal(snapshot.tasks[0].attempts, 1);
  assert.deepEqual(snapshot.claims, []);
  const replay = recoverExpiredClaims(snapshot, new Date(expiredAt.getTime() + 5_000));
  assert.equal(replay.tasks[0].attempts, 1);
});

test("stale worker cannot renew, checkpoint or settle after a lease is reclaimed", () => {
  let snapshot = claimTask({ tasks: [makeTask()], claims: [] }, "task-1", "worker-A", NOW, 10);
  const expiredAt = new Date(NOW.getTime() + 10_001);
  snapshot = recoverExpiredClaims(snapshot, expiredAt);
  snapshot = claimTask(snapshot, "task-1", "worker-B", new Date(expiredAt.getTime() + 1), 60);
  const staleNow = new Date(expiredAt.getTime() + 2);
  assert.throws(() => renewClaim(snapshot, "task-1", "worker-A", staleNow, 60), /current, unexpired claim/);
  assert.throws(() => checkpointClaim(snapshot, "task-1", "worker-A", "stale", staleNow), /current, unexpired claim/);
  assert.throws(() => finishTask(snapshot, "task-1", "worker-A", staleNow, true), /current, unexpired claim/);
  assert.equal(snapshot.tasks[0].owner, "worker-B");
});

test("naive timestamps are rejected instead of being interpreted in a host timezone", () => {
  assert.throws(() => claimTask({ tasks: [makeTask()], claims: [] }, "task-1", "worker-A", "2026-12-11T09:00:00", 10), /timezone-aware/);
});

test("heartbeat at exact expiry is rejected and cannot resurrect a claim", () => {
  const snapshot = claimTask({ tasks: [makeTask()], claims: [] }, "task-1", "worker-A", NOW, 10);
  assert.throws(() => renewClaim(snapshot, "task-1", "worker-A", new Date(NOW.getTime() + 10_000), 30), /current, unexpired claim/);
});

test("concurrent CAS mutations re-read and reapply pure mutations without losing either update", async () => {
  const store = new MemoryCasStore();
  store.synchronizeNextTwoLoads();
  const add = (id) => mutateSnapshot(store, (snapshot) => ({
    snapshot: { tasks: [...snapshot.tasks, makeTask(id)], claims: [...snapshot.claims] },
    value: id,
  }));
  const results = await Promise.all([add("left"), add("right")]);
  assert.deepEqual(results.map((item) => item.value).sort(), ["left", "right"]);
  assert.deepEqual(store.snapshot.tasks.map((task) => task.task_id).sort(), ["left", "right"]);
  assert.equal(store.blobSha, "rev-2");
});

test("simultaneous task claims permit only one owner to win", async () => {
  const store = new MemoryCasStore({ tasks: [makeTask()], claims: [] });
  store.synchronizeNextTwoLoads();
  const claim = (owner) => mutateSnapshot(store, (snapshot) => ({
    snapshot: claimTask(snapshot, "task-1", owner, NOW, 60), value: owner,
  }));
  const outcomes = await Promise.allSettled([claim("worker-A"), claim("worker-B")]);
  assert.equal(outcomes.filter((item) => item.status === "fulfilled").length, 1);
  assert.equal(outcomes.filter((item) => item.status === "rejected").length, 1);
  assert.equal(store.snapshot.claims.length, 1);
  assert.ok(["worker-A", "worker-B"].includes(store.snapshot.claims[0].owner));
});

test("concurrent expired-claim recovery increments the attempt only once", async () => {
  const claimed = claimTask({ tasks: [makeTask()], claims: [] }, "task-1", "worker-A", NOW, 10);
  const store = new MemoryCasStore(claimed);
  store.synchronizeNextTwoLoads();
  const recover = () => mutateSnapshot(store, (snapshot) => ({
    snapshot: recoverExpiredClaims(snapshot, new Date(NOW.getTime() + 11_000)),
    value: "recovered",
  }));
  await Promise.all([recover(), recover()]);
  assert.equal(store.snapshot.tasks[0].attempts, 1);
  assert.equal(store.snapshot.tasks[0].status, "queued");
  assert.deepEqual(store.snapshot.claims, []);
});

test("CAS conflicts are retried only with a fresh read and mutation re-evaluation", async () => {
  const store = new MemoryCasStore();
  let evaluations = 0;
  store.synchronizeNextTwoLoads();
  const a = mutateSnapshot(store, (snapshot) => {
    evaluations += 1;
    return { snapshot: { tasks: [...snapshot.tasks, makeTask("a")], claims: [] }, value: "a" };
  });
  const b = mutateSnapshot(store, (snapshot) => {
    evaluations += 1;
    return { snapshot: { tasks: [...snapshot.tasks, makeTask("b")], claims: [] }, value: "b" };
  });
  await Promise.all([a, b]);
  assert.ok(evaluations >= 3, "one mutation must be re-evaluated after the CAS loss");
});

test("GitHub Contents adapter uses the fixed central repo, branch, path and blob SHA", async () => {
  const snapshot = { tasks: [makeTask()], claims: [] };
  const raw = encodeSnapshot(snapshot);
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url: String(url), init });
    if (init.method === "GET") return response(200, {
      type: "file", content: b64(raw), sha: "blob-before", commit: { sha: "commit-before" },
    });
    return response(200, { content: { sha: "blob-after" }, commit: { sha: "commit-after" } });
  };
  const store = new GitHubContentsLedgerStore({ token: "test-token", fetchImpl });
  const loaded = await store.load();
  assert.equal(loaded.blobSha, "blob-before");
  assert.equal(loaded.commitSha, "commit-before");
  const saved = await store.save(snapshot, loaded.blobSha);
  assert.equal(saved.blobSha, "blob-after");
  assert.equal(saved.commitSha, "commit-after");
  assert.match(calls[0].url, new RegExp(DEFAULT_LEDGER_REPOSITORY.replace("/", "/")));
  assert.match(calls[0].url, new RegExp("ref=" + DEFAULT_LEDGER_BRANCH));
  const body = JSON.parse(calls[1].init.body);
  assert.equal(body.sha, "blob-before");
  assert.equal(body.branch, DEFAULT_LEDGER_BRANCH);
  assert.equal(atob(body.content), raw);
  assert.ok(calls[1].url.endsWith(DEFAULT_LEDGER_PATH));
});

test("adapter refuses arbitrary repositories and missing credentials", () => {
  assert.throws(() => new GitHubContentsLedgerStore({ token: "x", repository: "owner/other" }), /restricted/);
  assert.throws(() => new GitHubContentsLedgerStore({ token: "" }), /token is required/);
});

test("HTTP 409 is a CAS conflict while 422 is a validation error, not a conflict", async () => {
  const makeStore = (status) => new GitHubContentsLedgerStore({
    token: "test-token", fetchImpl: async () => response(status, { message: "failed" }),
  });
  await assert.rejects(() => makeStore(409).load(), LedgerConflictError);
  await assert.rejects(() => makeStore(422).load(), LedgerStoreError);
});

test("rate limits are deferred and permission failures are not misclassified", async () => {
  const rateStore = new GitHubContentsLedgerStore({ token: "x", fetchImpl: async () =>
    response(403, { message: "rate limit exceeded" }, { "x-ratelimit-remaining": "0", "retry-after": "3" }) });
  await assert.rejects(() => rateStore.load(), (error) => error instanceof LedgerRateLimitError && error.retryAfterMs === 3000);
  const secondary = new GitHubContentsLedgerStore({ token: "x", fetchImpl: async () =>
    response(403, { message: "You have exceeded a secondary rate limit" }, { "retry-after": "3" }) });
  await assert.rejects(() => secondary.load(), (error) => error instanceof LedgerRateLimitError && error.retryAfterMs === 3000);
  const forbidden = new GitHubContentsLedgerStore({ token: "x", fetchImpl: async () =>
    response(403, { message: "forbidden" }, { "retry-after": "3" }) });
  await assert.rejects(() => forbidden.load(), /HTTP 403/);
});

test("lost PUT response is reconciled by a read and is never blindly replayed", async () => {
  const snapshot = { tasks: [makeTask()], claims: [] };
  const raw = encodeSnapshot(snapshot);
  let putCount = 0;
  const fetchImpl = async (_url, init) => {
    if (init.method === "GET") return response(200, {
      type: "file", content: b64(raw), sha: "blob-after-write", commit: { sha: "commit-after-write" },
    });
    putCount += 1;
    throw new TypeError("simulated connection lost after commit");
  };
  const store = new GitHubContentsLedgerStore({ token: "test-token", fetchImpl });
  const saved = await store.save(snapshot, "blob-before-write");
  assert.equal(saved.blobSha, "blob-after-write");
  assert.equal(putCount, 1);
});

test("ambiguous lost PUT with a different latest snapshot fails as conflict", async () => {
  const intended = { tasks: [makeTask("intended")], claims: [] };
  const different = { tasks: [makeTask("other")], claims: [] };
  const fetchImpl = async (_url, init) => {
    if (init.method === "GET") return response(200, {
      type: "file", content: b64(encodeSnapshot(different)), sha: "newer-blob",
    });
    throw new TypeError("connection lost");
  };
  const store = new GitHubContentsLedgerStore({ token: "test-token", fetchImpl });
  await assert.rejects(() => store.save(intended, "old-blob"), LedgerConflictError);
});

test("ledger error messages never expose authorization or response bodies", async () => {
  const store = new GitHubContentsLedgerStore({ token: "do-not-leak", fetchImpl: async () =>
    response(401, { message: "secret token do-not-leak" }) });
  await assert.rejects(() => store.load(), (error) => {
    assert.equal(error.message.includes("do-not-leak"), false);
    return true;
  });
});


test("reconnaissance report and checked-out base must match the task's pinned evidence", () => {
  const task = makeTask();
  const report = {
    scan_id: SCAN,
    git: { head_sha: BASE },
    safe_project_context: { "README.md": "bounded project context" },
  };
  assert.equal(assertCurrentReconnaissance(task, report), true);
  assert.equal(assertExecutionBase(task, BASE), true);
  assert.throws(() => assertCurrentReconnaissance(task, {
    ...report, git: { head_sha: "c".repeat(40) },
  }), /does not match the claimed base commit/);
  assert.throws(() => assertCurrentReconnaissance(task, {
    ...report, scan_id: "d".repeat(64),
  }), /does not match the claimed base commit/);
  assert.throws(() => assertExecutionBase(task, "c".repeat(40)), /moved after reconnaissance/);
  assert.throws(() => assertCurrentReconnaissance(task, {
    scan_id: SCAN, git: { head_sha: BASE },
  }), /does not match the claimed base commit/);
});

test("decoded and loaded snapshots are deeply immutable before a mutation callback runs", async () => {
  const decoded = decodeSnapshot(encodeSnapshot({ tasks: [makeTask()], claims: [] }));
  assert.equal(Object.isFrozen(decoded), true);
  assert.equal(Object.isFrozen(decoded.tasks), true);
  assert.equal(Object.isFrozen(decoded.tasks[0].work_items[0].paths), true);
  const store = new MemoryCasStore({ tasks: [makeTask()], claims: [] });
  await assert.rejects(() => mutateSnapshot(store, (snapshot) => {
    snapshot.tasks[0].work_items[0].paths.push("README.md");
    return { snapshot, value: "should never persist" };
  }), TypeError);
  assert.deepEqual(store.snapshot.tasks[0].work_items[0].paths, [PATH]);
});
