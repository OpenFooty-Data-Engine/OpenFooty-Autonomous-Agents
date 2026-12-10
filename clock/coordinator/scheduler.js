import { SANDBOX_REPOSITORY, assertSandboxTarget, validateSandboxPatchEnvelope } from "./policy.js";

export const SANDBOX_TASK_STATUSES = Object.freeze([
  "queued", "running", "awaiting_review", "blocked", "completed", "failed",
]);
export const SANDBOX_FAILURE_KINDS = Object.freeze([
  "transient", "quota_exhausted", "cooldown", "configuration",
  "invalid_output", "refusal", "permission", "unknown",
]);

function taskPaths(task) {
  if (!Array.isArray(task.work_items) || task.work_items.length === 0) {
    throw new TypeError("sandbox_task_work_items_invalid");
  }
  const paths = [];
  for (const item of task.work_items) {
    if (!item || !Array.isArray(item.paths) || item.paths.length === 0) {
      throw new TypeError("sandbox_task_paths_invalid");
    }
    paths.push(...item.paths);
  }
  if (new Set(paths).size !== paths.length) {
    throw new TypeError("sandbox_task_duplicate_paths");
  }
  assertSandboxTarget(task.repository, paths);
  return paths;
}

function validateTask(task) {
  if (!task || typeof task !== "object" || Array.isArray(task) ||
      task.repository !== SANDBOX_REPOSITORY ||
      typeof task.task_id !== "string" || !task.task_id.trim() ||
      typeof task.title !== "string" || !task.title.trim() ||
      !Number.isSafeInteger(task.priority) || task.priority < 1 ||
      !SANDBOX_TASK_STATUSES.includes(task.status) ||
      !Array.isArray(task.dependencies) ||
      task.dependencies.some((id) => typeof id !== "string" || !id.trim()) ||
      new Set(task.dependencies).size !== task.dependencies.length ||
      task.dependencies.includes(task.task_id) ||
      !Number.isSafeInteger(task.attempts) || task.attempts < 0 ||
      !Number.isSafeInteger(task.max_attempts) ||
      task.max_attempts < 1 || task.attempts > task.max_attempts ||
      !Array.isArray(task.acceptance_criteria) ||
      task.acceptance_criteria.length === 0 ||
      task.acceptance_criteria.some((item) => typeof item !== "string" || !item.trim()) ||
      (task.owner !== null && task.owner !== undefined &&
        (typeof task.owner !== "string" || !task.owner.trim())) ||
      !Array.isArray(task.attempt_history) ||
      task.attempt_history.length > 20 ||
      task.attempt_history.some((item) =>
        typeof item !== "string" || !item.trim() || item.length > 120)) {
    throw new TypeError("sandbox_task_schema_invalid");
  }
  const paths = taskPaths(task);
  const scan = task.reconnaissance_sha || "";
  const base = task.reconnaissance_base_sha || "";
  if (Boolean(scan) !== Boolean(base) ||
      (scan && !/^[0-9a-f]{64}$/.test(scan)) ||
      (base && !/^[0-9a-f]{40}$/.test(base))) {
    throw new TypeError("sandbox_task_reconnaissance_invalid");
  }
  if (task.status === "running" && (!scan || !base)) {
    throw new TypeError("sandbox_running_task_requires_reconnaissance");
  }
  const workItemIds = [];
  for (const item of task.work_items) {
    if (!item || typeof item.item_id !== "string" || !item.item_id.trim() ||
        typeof item.title !== "string" || !item.title.trim() ||
        !Array.isArray(item.acceptance_criteria) ||
        item.acceptance_criteria.length === 0 ||
        item.acceptance_criteria.some((value) =>
          typeof value !== "string" || !value.trim())) {
      throw new TypeError("sandbox_task_work_item_schema_invalid");
    }
    workItemIds.push(item.item_id);
  }
  if (new Set(workItemIds).size !== workItemIds.length) {
    throw new TypeError("sandbox_task_duplicate_work_item_id");
  }
  return paths;
}

/**
 * Validate a proposed patch against the task's immutable reconnaissance manifest
 * before any executor accepts or applies it. The patch envelope is necessary but
 * not sufficient: its base and both path lists must match the validated task.
 */
export function validateSandboxPatchProposal(task, envelope) {
  const taskPathsList = validateTask(task);
  if (task.status !== "running" || !task.reconnaissance_base_sha) {
    throw new TypeError("sandbox_patch_task_not_reconnoitered");
  }
  const validated = validateSandboxPatchEnvelope(envelope);
  const expectedPaths = [...taskPathsList].sort();
  const allowedPaths = [...validated.allowedPaths].sort();
  const changedPaths = [...validated.changedPaths].sort();
  if (validated.repository !== task.repository ||
      validated.baseSha !== task.reconnaissance_base_sha ||
      JSON.stringify(allowedPaths) !== JSON.stringify(expectedPaths) ||
      JSON.stringify(changedPaths) !== JSON.stringify(expectedPaths)) {
    throw new TypeError("sandbox_patch_proposal_manifest_mismatch");
  }
  return validated;
}
/** Deterministic, sandbox-only, path-conflict-aware queue selection. */
export function selectReadySandboxTasks(
  tasks,
  { completedIds = [], lockedPaths = [], maxConcurrent = 1 } = {},
) {
  if (!Array.isArray(tasks) || !Number.isSafeInteger(maxConcurrent) || maxConcurrent < 1) {
    throw new TypeError("sandbox_scheduler_arguments_invalid");
  }
  const completed = new Set(completedIds);
  const reserved = new Set(lockedPaths);
  const candidates = [];
  const seenIds = new Set();

  for (const task of tasks) {
    if (!task || task.repository !== SANDBOX_REPOSITORY) continue;
    const paths = validateTask(task);
    if (seenIds.has(task.task_id)) throw new TypeError("sandbox_duplicate_task_id");
    seenIds.add(task.task_id);
    if (task.status === "running") paths.forEach((path) => reserved.add(path));
    if (task.status === "queued" &&
        task.dependencies.every((dependency) => completed.has(dependency))) {
      candidates.push({ task, paths });
    }
  }

  candidates.sort((a, b) =>
    a.task.priority - b.task.priority ||
    a.task.task_id.localeCompare(b.task.task_id)
  );
  const selected = [];
  for (const candidate of candidates) {
    if (candidate.paths.some((path) => reserved.has(path))) continue;
    selected.push(candidate.task);
    candidate.paths.forEach((path) => reserved.add(path));
    if (selected.length >= maxConcurrent) break;
  }
  return selected;
}

/** Return a detached copy so transitions never share mutable caller-owned arrays. */
function cloneTask(task) {
  return {
    ...task,
    work_items: task.work_items.map((item) => ({
      ...item,
      paths: [...item.paths],
      acceptance_criteria: [...item.acceptance_criteria],
    })),
    acceptance_criteria: [...task.acceptance_criteria],
    dependencies: [...task.dependencies],
    attempt_history: [...task.attempt_history],
  };
}

/** Preserve Python scheduler retry semantics without persisting model/error text. */
export function applySandboxFailure(task, failureKind) {
  validateTask(task);
  const kind = SANDBOX_FAILURE_KINDS.includes(failureKind) ? failureKind : "unknown";
  const next = cloneTask(task);
  if (kind === "cooldown") {
    next.status = "queued";
    next.owner = null;
    next.last_error = "A configured provider or GitHub API is temporarily rate limited or cooling down";
    return next;
  }
  if (kind === "transient" || kind === "invalid_output") {
    next.attempts += 1;
    next.status = next.attempts >= next.max_attempts ? "failed" : "queued";
    next.owner = null;
    next.last_error = kind;
    next.attempt_history = [
      ...next.attempt_history,
      "attempt=" + next.attempts + ";failure=" + kind,
    ].slice(-20);
    return next;
  }
  if (["quota_exhausted", "configuration", "permission", "unknown"].includes(kind)) {
    next.status = "blocked";
    next.owner = null;
    next.last_error = kind;
    next.attempt_history = [
      ...next.attempt_history,
      "attempt=" + next.attempts + ";failure=" + kind,
    ].slice(-20);
    return next;
  }
  next.status = "failed";
  next.owner = null;
  next.last_error = kind;
  next.attempt_history = [
    ...next.attempt_history,
    "attempt=" + next.attempts + ";failure=" + kind,
  ].slice(-20);
  return next;
}
