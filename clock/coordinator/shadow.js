import { validateSnapshot } from "./ledger.js";
import { SANDBOX_REPOSITORY } from "./policy.js";
import { selectReadySandboxTasks } from "./scheduler.js";

function validObservationTime(value) {
  return typeof value === "string" &&
    Number.isFinite(Date.parse(value)) &&
    new Date(value).toISOString() === value;
}

/**
 * Build a deterministic, read-only view of sandbox queue readiness.
 * This function never claims tasks, changes attempts, or mutates the ledger.
 */
export function buildShadowLedgerObservation(
  snapshot,
  { observedAt = new Date().toISOString(), maxConcurrent = 1 } = {},
) {
  validateSnapshot(snapshot);
  if (!validObservationTime(observedAt)) {
    throw new TypeError("Shadow observation time must be a canonical ISO timestamp");
  }
  if (maxConcurrent !== 1) {
    throw new TypeError("Shadow observation concurrency is fixed at one");
  }

  const sandboxTasks = snapshot.tasks.filter(
    (task) => task.repository === SANDBOX_REPOSITORY,
  );
  const completedIds = snapshot.tasks
    .filter((task) => task.status === "completed")
    .map((task) => task.task_id);
  const ready = selectReadySandboxTasks(snapshot.tasks, {
    completedIds,
    maxConcurrent: 1,
  });

  const count = (status) => sandboxTasks.filter((task) => task.status === status).length;
  return Object.freeze({
    schema_version: 1,
    status: "observed",
    observed_at: observedAt,
    target_repository: SANDBOX_REPOSITORY,
    ledger_task_count: snapshot.tasks.length,
    sandbox_task_count: sandboxTasks.length,
    sandbox_queued_count: count("queued"),
    sandbox_running_count: count("running"),
    sandbox_blocked_count: count("blocked"),
    sandbox_failed_count: count("failed"),
    sandbox_completed_count: count("completed"),
    ready_task_ids: Object.freeze(ready.map((task) => task.task_id)),
  });
}

/** Read one ledger version and bind the observation to its blob revision. */
export async function observeShadowLedger(store, observedAt) {
  if (!store || typeof store.load !== "function") {
    throw new TypeError("A read-capable task ledger store is required");
  }
  const version = await store.load();
  if (!version || typeof version.blobSha !== "string" || !version.blobSha.trim()) {
    throw new TypeError("Shadow ledger read omitted its blob revision");
  }
  return Object.freeze({
    ...buildShadowLedgerObservation(version.snapshot, { observedAt }),
    ledger_blob_sha: version.blobSha,
  });
}
