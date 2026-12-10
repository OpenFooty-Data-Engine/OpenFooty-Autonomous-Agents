import { SANDBOX_REPOSITORY, assertSandboxTarget } from "./policy.js";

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
      task.max_attempts < 1 || task.max_attempts > 3 ||
      task.attempts > task.max_attempts) {
    throw new TypeError("sandbox_task_schema_invalid");
  }
  const paths = taskPaths(task);
  if (task.status === "running" &&
      (!/^[0-9a-f]{64}$/.test(task.reconnaissance_sha || "") ||
       !/^[0-9a-f]{40}$/.test(task.reconnaissance_base_sha || ""))) {
    throw new TypeError("sandbox_running_task_requires_reconnaissance");
  }
  return paths;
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

/** Preserve Python scheduler retry semantics without persisting model/error text. */
export function applySandboxFailure(task, failureKind) {
  validateTask(task);
  if (!SANDBOX_FAILURE_KINDS.includes(failureKind)) {
    failureKind = "unknown";
  }
  const next = { ...task, dependencies: [...task.dependencies] };
  if (failureKind === "cooldown") {
    next.status = "queued";
    next.owner = null;
    next.last_error = "A configured provider or GitHub API is temporarily rate limited or cooling down";
    return next;
  }
  if (failureKind === "transient" || failureKind === "invalid_output") {
    next.attempts += 1;
    next.status = next.attempts >= next.max_attempts ? "failed" : "queued";
    next.owner = null;
    next.last_error = failureKind;
    next.attempt_history = [
      ...(Array.isArray(task.attempt_history) ? task.attempt_history : []),
      `attempt=${next.attempts};failure=${failureKind}`,
    ].slice(-20);
    return next;
  }
  if (["quota_exhausted", "configuration", "permission", "unknown"].includes(failureKind)) {
    next.status = "blocked";
    next.owner = null;
    next.last_error = failureKind;
    next.attempt_history = [
      ...(Array.isArray(task.attempt_history) ? task.attempt_history : []),
      `attempt=${next.attempts};failure=${failureKind}`,
    ].slice(-20);
    return next;
  }
  next.status = "failed";
  next.owner = null;
  next.last_error = failureKind;
  next.attempt_history = [
    ...(Array.isArray(task.attempt_history) ? task.attempt_history : []),
    `attempt=${next.attempts};failure=${failureKind}`,
  ].slice(-20);
  return next;
}
