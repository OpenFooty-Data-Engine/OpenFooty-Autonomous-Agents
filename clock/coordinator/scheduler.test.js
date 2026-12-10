import assert from "node:assert/strict";
import test from "node:test";

import { SANDBOX_REPOSITORY } from "./policy.js";
import {
  applySandboxFailure,
  selectReadySandboxTasks,
  validateSandboxPatchProposal,
} from "./scheduler.js";

const path = "tests/test_agent_sandbox.py";
function task(id, priority, overrides = {}) {
  return {
    task_id: id,
    repository: SANDBOX_REPOSITORY,
    title: id,
    priority,
    work_items: [{ item_id: `${id}-work`, title: id, paths: [path], acceptance_criteria: ["tests pass"] }],
    acceptance_criteria: ["tests pass"],
    dependencies: [],
    status: "queued",
    owner: null,
    attempts: 0,
    max_attempts: 3,
    reconnaissance_sha: "",
    reconnaissance_base_sha: "",
    attempt_history: [],
    ...overrides,
  };
}

function patchEnvelope(overrides = {}) {
  return {
    repository: SANDBOX_REPOSITORY,
    baseSha: "b".repeat(40),
    allowedPaths: [path],
    changedPaths: [path],
    patchSha256: "c".repeat(64),
    resultTreeSha: "d".repeat(40),
    ...overrides,
  };
}

test("patch proposals must match the validated task paths and reconnaissance base", () => {
  const running = task("proposal", 1, { status: "running", owner: "worker", reconnaissance_sha: "a".repeat(64), reconnaissance_base_sha: "b".repeat(40) });
  const accepted = validateSandboxPatchProposal(running, patchEnvelope());
  assert.equal(accepted.baseSha, running.reconnaissance_base_sha);
  assert.equal(Object.isFrozen(accepted), true);
  assert.throws(() => validateSandboxPatchProposal(running, patchEnvelope({ changedPaths: ["README.md"] })), /sandbox_path_allowlist_violation/);
  assert.throws(() => validateSandboxPatchProposal(running, patchEnvelope({ baseSha: "e".repeat(40) })), /sandbox_patch_proposal_manifest_mismatch/);
  assert.throws(() => validateSandboxPatchProposal(running, patchEnvelope({ allowedPaths: ["tests/test_agent_sandbox.py", "README.md"] })), /sandbox_path_allowlist_violation/);
  assert.throws(() => validateSandboxPatchProposal(task("queued", 1), patchEnvelope()), /sandbox_patch_task_not_reconnoitered/);
});
test("selects the highest-priority sandbox task with deterministic task-id tie breaking", () => {
  const selected = selectReadySandboxTasks([
    task("z", 2),
    task("b", 1),
    task("a", 1),
  ], { maxConcurrent: 1 });
  assert.deepEqual(selected.map((item) => item.task_id), ["a"]);
});

test("ignores non-sandbox queued tasks and excludes unsatisfied dependencies", () => {
  const other = task("other", 1, {
    repository: "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents",
    work_items: [{ paths: [path] }],
  });
  const blockedByDependency = task("dependent", 1, {
    dependencies: ["prerequisite"],
  });
  assert.deepEqual(selectReadySandboxTasks([other, blockedByDependency]), []);
});

test("running task locks its path and prevents overlapping dispatch", () => {
  const running = task("running", 1, {
    status: "running",
    reconnaissance_sha: "a".repeat(64),
    reconnaissance_base_sha: "b".repeat(40),
  });
  const queued = task("queued", 2);
  assert.deepEqual(selectReadySandboxTasks([running, queued]), []);
});

test("rejects tasks whose model-controlled paths exceed sandbox policy", () => {
  const invalid = task("invalid", 1, { work_items: [{ item_id: "invalid-work", title: "invalid", paths: ["README.md"], acceptance_criteria: ["tests pass"] }] });
  assert.throws(() => selectReadySandboxTasks([invalid]), /sandbox_path_allowlist_violation/);
});

test("rejects malformed reconnaissance fields even before a task becomes running", () => {
  const invalid = task("bad-scan", 1, {
    reconnaissance_sha: "not-a-sha",
    reconnaissance_base_sha: "b".repeat(40),
  });
  assert.throws(() => selectReadySandboxTasks([invalid]), /sandbox_task_reconnaissance_invalid/);
});

test("rejects duplicate allowed paths across task work items", () => {
  const invalid = task("duplicate-path", 1, {
    work_items: [
      { item_id: "one", title: "one", paths: [path], acceptance_criteria: ["one"] },
      { item_id: "two", title: "two", paths: [path], acceptance_criteria: ["two"] },
    ],
  });
  assert.throws(() => selectReadySandboxTasks([invalid]), /sandbox_task_duplicate_paths/);
});

test("cooldown defers without consuming task attempts", () => {
  const original = task("cooldown", 1, { status: "running", owner: "worker",
    reconnaissance_sha: "a".repeat(64), reconnaissance_base_sha: "b".repeat(40) });
  const next = applySandboxFailure(original, "cooldown");
  assert.equal(next.status, "queued");
  assert.equal(next.attempts, 0);
  assert.equal(next.owner, null);
});

test("transient failures consume bounded attempts and eventually fail", () => {
  let current = task("retry", 1, { attempts: 1 });
  current = applySandboxFailure(current, "transient");
  assert.equal(current.status, "queued");
  assert.equal(current.attempts, 2);
  current = applySandboxFailure(current, "transient");
  assert.equal(current.status, "failed");
  assert.equal(current.attempts, 3);
});

test("quota/configuration/permission failures block instead of burning attempts", () => {
  for (const kind of ["quota_exhausted", "configuration", "permission", "unknown"]) {
    const next = applySandboxFailure(task(kind, 1), kind);
    assert.equal(next.status, "blocked");
    assert.equal(next.attempts, 0);
  }
});

test("refusal is terminal and does not route around model safety", () => {
  const next = applySandboxFailure(task("refusal", 1), "refusal");
  assert.equal(next.status, "failed");
  assert.equal(next.attempts, 0);
});


test("failure transitions do not mutate or share nested caller-owned task data", () => {
  const original = task("immutable", 1, {
    status: "running",
    owner: "worker",
    reconnaissance_sha: "a".repeat(64),
    reconnaissance_base_sha: "b".repeat(40),
    attempt_history: ["attempt=1;failure=transient"],
  });
  Object.freeze(original.work_items[0].paths);
  Object.freeze(original.work_items[0].acceptance_criteria);
  Object.freeze(original.work_items[0]);
  Object.freeze(original.work_items);
  Object.freeze(original.acceptance_criteria);
  Object.freeze(original.dependencies);
  Object.freeze(original.attempt_history);
  Object.freeze(original);

  const next = applySandboxFailure(original, "transient");
  assert.equal(original.status, "running");
  assert.equal(original.owner, "worker");
  assert.equal(original.attempts, 0);
  assert.equal(next.status, "queued");
  assert.equal(next.owner, null);
  assert.equal(next.attempts, 1);
  assert.notEqual(next.work_items, original.work_items);
  assert.notEqual(next.work_items[0].paths, original.work_items[0].paths);
  assert.notEqual(next.dependencies, original.dependencies);
  assert.notEqual(next.attempt_history, original.attempt_history);
});
