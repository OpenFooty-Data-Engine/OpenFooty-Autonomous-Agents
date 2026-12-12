/**
 * JavaScript parity layer for the Python task ledger.
 *
 * The GitHub Contents blob SHA is the storage revision. The Durable Object clock
 * is deliberately not used as the task ledger. All mutations are pure and must
 * be re-applied to a freshly loaded snapshot after a CAS conflict.
 */

export const LEDGER_SCHEMA_VERSION = 1;
export const DEFAULT_LEDGER_REPOSITORY =
  "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents";
export const DEFAULT_LEDGER_BRANCH = "agent-ledger";
export const DEFAULT_LEDGER_PATH = "state/task-ledger.json";

export const TASK_STATUSES = Object.freeze([
  "queued", "running", "awaiting_review", "blocked", "completed", "failed",
]);
export const TASK_ROLES = Object.freeze([
  "coordinator", "engineering", "engineering2", "evidence_review",
  "testing_recovery", "e2e_readiness", "data_validation", "research_docs",
]);
export const ALLOWED_REPOSITORIES = Object.freeze([
  "OpenFooty-Data-Engine/football-prediction-app",
  "OpenFooty-Data-Engine/OpenFooty-Data-Engine",
  "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox",
  "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents",
]);

const SHA256 = /^[0-9a-f]{64}$/;
const SHA40 = /^[0-9a-f]{40}$/;

export class LedgerStoreError extends Error {
  constructor(message, options) { super(message, options); this.name = "LedgerStoreError"; }
}
export class LedgerConflictError extends LedgerStoreError {
  constructor(message = "Ledger compare-and-swap conflict; reload before retrying") {
    super(message); this.name = "LedgerConflictError";
  }
}
export class LedgerAccessError extends LedgerStoreError {
  constructor(message) { super(message); this.name = "LedgerAccessError"; }
}
export class LedgerTransportError extends LedgerStoreError {
  constructor(message, options) { super(message, options); this.name = "LedgerTransportError"; }
}
export class LedgerRateLimitError extends LedgerTransportError {
  constructor(retryAfterMs = 60_000) {
    super("GitHub temporarily rate-limited the task ledger");
    this.name = "LedgerRateLimitError";
    this.retryAfterMs = Math.max(0, Number(retryAfterMs) || 0);
  }
}

function isRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
function isString(value) { return typeof value === "string"; }
function nonEmpty(value) { return isString(value) && value.trim().length > 0; }
function unique(values) { return new Set(values).size === values.length; }
function integer(value, min = 0) { return Number.isSafeInteger(value) && value >= min; }
function own(value, key) { return Object.prototype.hasOwnProperty.call(value, key); }
function isoTimestamp(value) {
  if (!nonEmpty(value) || !/(?:Z|[+-]\d{2}:\d{2})$/i.test(value)) return null;
  const time = Date.parse(value);
  return Number.isFinite(time) ? time : null;
}

function canonicalize(value) {
  if (Array.isArray(value)) return value.map(canonicalize);
  if (!isRecord(value)) return value;
  return Object.fromEntries(Object.keys(value).sort().map((key) => [key, canonicalize(value[key])]));
}
export function canonicalJson(value) {
  // Python json.dumps(..., sort_keys=True, separators=(",", ":")) defaults
  // to ensure_ascii=True. Escape non-ASCII code units for byte-compatible v1.
  return JSON.stringify(canonicalize(value)).replace(/[\u007f-\uffff]/g, (character) =>
    "\\u" + character.charCodeAt(0).toString(16).padStart(4, "0"));
}

function normalizeWorkItem(item) {
  return {
    item_id: item.item_id,
    title: item.title,
    paths: [...item.paths],
    acceptance_criteria: [...item.acceptance_criteria],
  };
}
function normalizeTask(task) {
  return {
    task_id: task.task_id,
    repository: task.repository,
    title: task.title,
    priority: task.priority,
    work_items: task.work_items.map(normalizeWorkItem),
    acceptance_criteria: [...task.acceptance_criteria],
    dependencies: [...task.dependencies],
    status: task.status,
    owner: own(task, "owner") ? task.owner : null,
    attempts: task.attempts,
    max_attempts: task.max_attempts,
    checkpoint: own(task, "checkpoint") ? task.checkpoint : "",
    last_error: own(task, "last_error") ? task.last_error : "",
    reconnaissance_sha: own(task, "reconnaissance_sha") ? task.reconnaissance_sha : "",
    reconnaissance_base_sha: own(task, "reconnaissance_base_sha") ? task.reconnaissance_base_sha : "",
    repair_of: own(task, "repair_of") ? task.repair_of : null,
    role: own(task, "role") ? task.role : "engineering",
    attempt_history: [...task.attempt_history],
    repair_pull_request: own(task, "repair_pull_request") ? task.repair_pull_request : null,
    repair_branch: own(task, "repair_branch") ? task.repair_branch : "",
    repair_head_sha: own(task, "repair_head_sha") ? task.repair_head_sha : "",
    repair_pr_base_sha: own(task, "repair_pr_base_sha") ? task.repair_pr_base_sha : "",
  };
}

export function validateTaskRecord(task) {
  if (!isRecord(task) || !nonEmpty(task.task_id) || !nonEmpty(task.title)) {
    throw new TypeError("Task identity and title are required");
  }
  if (!ALLOWED_REPOSITORIES.includes(task.repository)) {
    throw new TypeError("Task repository is outside the approved project scope");
  }
  const role = own(task, "role") ? task.role : "engineering";
  if (!TASK_ROLES.includes(role)) {
    throw new TypeError("Task must be assigned to a defined non-auditor agent seat");
  }
  if (!integer(task.priority, 1)) throw new TypeError("Priority must be a positive integer");
  if (!Array.isArray(task.work_items) || task.work_items.length === 0 ||
      !Array.isArray(task.acceptance_criteria) || task.acceptance_criteria.length === 0) {
    throw new TypeError("Task requires scoped work items and acceptance criteria");
  }
  if (!integer(task.attempts) || !integer(task.max_attempts, 1) ||
      task.attempts > task.max_attempts) {
    throw new TypeError("Task retry counters are invalid");
  }
  if (!TASK_STATUSES.includes(task.status)) throw new TypeError("Task status is invalid");
  const scan = task.reconnaissance_sha ?? "";
  const base = task.reconnaissance_base_sha ?? "";
  if ((scan && !SHA256.test(scan)) || (base && !SHA40.test(base)) ||
      Boolean(scan) !== Boolean(base)) {
    throw new TypeError("Task reconnaissance evidence is invalid");
  }
  if (task.status === "running" && (!scan || !base)) {
    throw new TypeError("A repository reconnaissance scan bound to a commit is required before work can run");
  }
  if (task.owner !== null && task.owner !== undefined && !nonEmpty(task.owner)) {
    throw new TypeError("Task owner must be non-empty when assigned");
  }
  if (task.repair_of !== null && task.repair_of !== undefined &&
      (!nonEmpty(task.repair_of) || task.repair_of === task.task_id)) {
    throw new TypeError("Repair task must reference a different, non-empty original task ID");
  }
  if (role === "engineering2" && !task.repair_of) {
    throw new TypeError("Engineering 2 accepts reviewer-repair tasks only");
  }
  const repairMetadata = [
    task.repair_pull_request !== null && task.repair_pull_request !== undefined,
    Boolean(task.repair_branch),
    Boolean(task.repair_head_sha),
    Boolean(task.repair_pr_base_sha),
  ];
  if (repairMetadata.some(Boolean) && !repairMetadata.every(Boolean)) {
    throw new TypeError("In-place repair requires the PR number, branch, exact head and tested base");
  }
  if (task.repair_pull_request !== null && task.repair_pull_request !== undefined &&
      (!integer(task.repair_pull_request, 1) || role !== "engineering2" || !task.repair_of)) {
    throw new TypeError("In-place PR repair metadata is restricted to Engineering 2 repair tasks");
  }
  if (task.repair_branch &&
      (!isString(task.repair_branch) || !/^[A-Za-z0-9][A-Za-z0-9._/-]{0,239}$/.test(task.repair_branch) ||
       task.repair_branch.includes("..") || task.repair_branch.includes("//") ||
       task.repair_branch.includes("@{") || /[/.]$/.test(task.repair_branch))) {
    throw new TypeError("In-place repair branch name is invalid");
  }
  if ((task.repair_head_sha && (!isString(task.repair_head_sha) || !SHA40.test(task.repair_head_sha))) ||
      (task.repair_pr_base_sha && (!isString(task.repair_pr_base_sha) || !SHA40.test(task.repair_pr_base_sha)))) {
    throw new TypeError("In-place repair requires full reviewed-head and tested-base SHAs");
  }
  if (!Array.isArray(task.attempt_history) || task.attempt_history.length > 20 ||
      task.attempt_history.some((entry) => !nonEmpty(entry) || entry.length > 120)) {
    throw new TypeError("Task attempt history is invalid or exceeds its retention bound");
  }
  const workIds = [];
  const paths = [];
  for (const item of task.work_items) {
    if (!isRecord(item) || !nonEmpty(item.item_id) || !nonEmpty(item.title) ||
        !Array.isArray(item.paths) || item.paths.length === 0 ||
        !Array.isArray(item.acceptance_criteria) || item.acceptance_criteria.length === 0 ||
        item.paths.some((path) => !nonEmpty(path)) ||
        item.acceptance_criteria.some((criterion) => !nonEmpty(criterion))) {
      throw new TypeError("Every work item needs a title, valid paths and acceptance criteria");
    }
    workIds.push(item.item_id);
    paths.push(...item.paths);
  }
  if (!unique(workIds)) throw new TypeError("Work item IDs must be non-empty and unique");
  if (!unique(paths)) throw new TypeError("Task work items cannot claim the same path twice");
  if (!Array.isArray(task.dependencies) ||
      task.dependencies.some((id) => !nonEmpty(id)) ||
      !unique(task.dependencies) || task.dependencies.includes(task.task_id)) {
    throw new TypeError("Task dependencies must be non-empty, unique and cannot include the task itself");
  }
  return true;
}

export function validateSnapshot(snapshot) {
  if (!isRecord(snapshot) || !Array.isArray(snapshot.tasks) || !Array.isArray(snapshot.claims)) {
    throw new TypeError("Ledger snapshot structure is invalid");
  }
  const taskIds = snapshot.tasks.map((task) => task?.task_id);
  if (taskIds.some((id) => !nonEmpty(id)) || !unique(taskIds)) {
    throw new TypeError("Task IDs must be unique in the ledger");
  }
  const byId = new Map(snapshot.tasks.map((task) => [task.task_id, task]));
  for (const task of snapshot.tasks) validateTaskRecord(task);
  const claimIds = [];
  const claimById = new Map();
  for (const claim of snapshot.claims) {
    if (!isRecord(claim) || !nonEmpty(claim.task_id) || !nonEmpty(claim.owner) ||
        !byId.has(claim.task_id)) {
      throw new TypeError("Claim must reference an existing task and owner");
    }
    const task = byId.get(claim.task_id);
    if (task.status !== "running") throw new TypeError("Only running tasks may have active claims");
    if (task.owner !== claim.owner) throw new TypeError("Claim owner does not match task owner");
    const claimedAt = isoTimestamp(claim.claimed_at);
    const expiresAt = isoTimestamp(claim.expires_at);
    if (claimedAt === null || expiresAt === null) throw new TypeError("Ledger timestamps must be timezone-aware");
    if (expiresAt <= claimedAt) throw new TypeError("Claim expiry must be later than claim creation");
    claimIds.push(claim.task_id);
    claimById.set(claim.task_id, claim);
  }
  if (!unique(claimIds)) throw new TypeError("A task cannot have multiple simultaneous claims");
  for (const task of snapshot.tasks) {
    if (task.status === "running" && !claimById.has(task.task_id)) {
      throw new TypeError("Every running task must have a durable claim lease");
    }
  }
  return true;
}

function deepFreeze(value) {
  if (value && typeof value === "object" && !Object.isFrozen(value)) {
    for (const child of Object.values(value)) deepFreeze(child);
    Object.freeze(value);
  }
  return value;
}

/** Bind a task to the exact scan report and base commit produced by trusted reconnaissance. */
export function assertCurrentReconnaissance(task, report) {
  validateTaskRecord(task);
  if (!isRecord(report) || report.scan_id !== task.reconnaissance_sha ||
      !isRecord(report.git) || report.git.head_sha !== task.reconnaissance_base_sha ||
      !isRecord(report.safe_project_context)) {
    throw new TypeError("Task reconnaissance does not match the claimed base commit");
  }
  return true;
}

/** Recheck the actual checkout immediately before patch application. */
export function assertExecutionBase(task, actualBaseSha) {
  validateTaskRecord(task);
  if (!SHA40.test(actualBaseSha || "") || actualBaseSha !== task.reconnaissance_base_sha) {
    throw new TypeError("Target repository moved after reconnaissance; retry with a fresh scan");
  }
  return true;
}

export function createEmptySnapshot() { return deepFreeze({ tasks: [], claims: [] }); }

export function encodeSnapshot(snapshot) {
  validateSnapshot(snapshot);
  const payload = {
    version: LEDGER_SCHEMA_VERSION,
    tasks: snapshot.tasks.map(normalizeTask),
    claims: snapshot.claims.map((claim) => ({
      task_id: claim.task_id,
      owner: claim.owner,
      claimed_at: claim.claimed_at,
      expires_at: claim.expires_at,
    })),
  };
  return canonicalJson(payload);
}

export function decodeSnapshot(raw) {
  let payload;
  try { payload = JSON.parse(raw); }
  catch { throw new TypeError("Ledger JSON is invalid"); }
  if (!isRecord(payload) || payload.version !== LEDGER_SCHEMA_VERSION ||
      !Array.isArray(payload.tasks) || !Array.isArray(payload.claims)) {
    throw new TypeError("Unsupported ledger format version or structure");
  }
  const tasks = payload.tasks.map((item) => {
    if (!isRecord(item) || !Array.isArray(item.work_items)) {
      throw new TypeError("Ledger task structure is invalid");
    }
    const task = {
      task_id: item.task_id,
      repository: item.repository,
      title: item.title,
      priority: item.priority,
      work_items: item.work_items.map((work) => ({
        item_id: work?.item_id,
        title: work?.title,
        paths: Array.isArray(work?.paths) ? [...work.paths] : work?.paths,
        acceptance_criteria: Array.isArray(work?.acceptance_criteria)
          ? [...work.acceptance_criteria] : work?.acceptance_criteria,
      })),
      acceptance_criteria: Array.isArray(item.acceptance_criteria) ? [...item.acceptance_criteria] : item.acceptance_criteria,
      dependencies: own(item, "dependencies") ? (Array.isArray(item.dependencies) ? [...item.dependencies] : item.dependencies) : [],
      status: item.status,
      owner: item.owner ?? null,
      attempts: own(item, "attempts") ? item.attempts : 0,
      max_attempts: own(item, "max_attempts") ? item.max_attempts : 3,
      checkpoint: own(item, "checkpoint") ? item.checkpoint : "",
      last_error: own(item, "last_error") ? item.last_error : "",
      reconnaissance_sha: own(item, "reconnaissance_sha") ? item.reconnaissance_sha : "",
      reconnaissance_base_sha: own(item, "reconnaissance_base_sha") ? item.reconnaissance_base_sha : "",
      repair_of: own(item, "repair_of") ? item.repair_of : null,
      role: own(item, "role") ? item.role : "engineering",
      attempt_history: own(item, "attempt_history") ? (Array.isArray(item.attempt_history) ? [...item.attempt_history] : item.attempt_history) : [],
      repair_pull_request: own(item, "repair_pull_request") ? item.repair_pull_request : null,
      repair_branch: own(item, "repair_branch") ? item.repair_branch : "",
      repair_head_sha: own(item, "repair_head_sha") ? item.repair_head_sha : "",
      repair_pr_base_sha: own(item, "repair_pr_base_sha") ? item.repair_pr_base_sha : "",
    };
    validateTaskRecord(task);
    return task;
  });
  const claims = payload.claims.map((claim) => ({
    task_id: claim?.task_id,
    owner: claim?.owner,
    claimed_at: claim?.claimed_at,
    expires_at: claim?.expires_at,
  }));
  const snapshot = { tasks, claims };
  validateSnapshot(snapshot);
  return deepFreeze(snapshot);
}

function toDate(now) {
  if (!(now instanceof Date) && !(typeof now === "string" && /(?:Z|[+-]\d{2}:\d{2})$/i.test(now))) {
    throw new TypeError("Ledger clock must be timezone-aware");
  }
  const date = now instanceof Date ? new Date(now.getTime()) : new Date(now);
  if (!Number.isFinite(date.getTime())) throw new TypeError("Ledger clock must return a valid timestamp");
  return date;
}
function iso(date) {
  return date.toISOString().replace(/\.(\d{3})Z$/, (_match, milliseconds) =>
    Number(milliseconds) === 0 ? "+00:00" : "." + milliseconds + "000+00:00");
}
function copyTask(task, changes) {
  return { ...task, ...changes,
    work_items: task.work_items.map((item) => ({
      ...item, paths: [...item.paths], acceptance_criteria: [...item.acceptance_criteria],
    })),
    acceptance_criteria: [...task.acceptance_criteria],
    dependencies: [...task.dependencies],
    attempt_history: [...task.attempt_history],
  };
}

export function recoverExpiredClaims(snapshot, now) {
  validateSnapshot(snapshot);
  const current = toDate(now).getTime();
  const tasks = new Map(snapshot.tasks.map((task) => [task.task_id, task]));
  const activeClaims = [];
  for (const claim of snapshot.claims) {
    if (isoTimestamp(claim.expires_at) > current) {
      activeClaims.push({ ...claim });
      continue;
    }
    const task = tasks.get(claim.task_id);
    const attempts = task.attempts + 1;
    const status = attempts < task.max_attempts ? "queued" : "failed";
    tasks.set(task.task_id, copyTask(task, {
      status, owner: null, attempts,
      last_error: "Task claim lease expired before a terminal result",
      attempt_history: [...task.attempt_history, "attempt=" + attempts + ";failure=lease_expired"],
    }));
  }
  const updated = {
    tasks: snapshot.tasks.map((task) => tasks.get(task.task_id)),
    claims: activeClaims,
  };
  validateSnapshot(updated);
  return updated;
}

export function claimTask(snapshot, taskId, owner, now, leaseSeconds = 900) {
  if (!nonEmpty(owner)) throw new TypeError("A non-empty task owner is required");
  if (!integer(leaseSeconds, 1)) throw new TypeError("Lease duration must be a positive integer");
  const current = toDate(now);
  const recovered = recoverExpiredClaims(snapshot, current);
  const tasks = new Map(recovered.tasks.map((task) => [task.task_id, task]));
  const task = tasks.get(taskId);
  if (!task) throw new TypeError("Task does not exist");
  if (task.status !== "queued") throw new TypeError("Only queued tasks can be claimed");
  if (task.attempts >= task.max_attempts) throw new TypeError("Task retry budget is exhausted");
  const targetPaths = new Set(task.work_items.flatMap((item) => item.paths));
  for (const other of recovered.tasks) {
    if (other.repository !== task.repository || other.status !== "running") continue;
    for (const item of other.work_items) {
      if (item.paths.some((path) => targetPaths.has(path))) {
        throw new TypeError("Task paths conflict with an active claim in the same repository");
      }
    }
  }
  const claim = {
    task_id: taskId,
    owner: owner.trim(),
    claimed_at: iso(current),
    expires_at: iso(new Date(current.getTime() + leaseSeconds * 1000)),
  };
  tasks.set(taskId, copyTask(task, { status: "running", owner: owner.trim() }));
  const updated = {
    tasks: recovered.tasks.map((item) => tasks.get(item.task_id)),
    claims: [...recovered.claims.map((item) => ({ ...item })), claim],
  };
  validateSnapshot(updated);
  return updated;
}

function requireLiveClaim(snapshot, taskId, owner, now) {
  validateSnapshot(snapshot);
  const current = toDate(now).getTime();
  const claim = snapshot.claims.find((item) => item.task_id === taskId);
  if (!claim || claim.owner !== owner || isoTimestamp(claim.expires_at) <= current) {
    throw new TypeError("A current, unexpired claim by this owner is required");
  }
  return claim;
}

export function renewClaim(snapshot, taskId, owner, now, leaseSeconds = 900) {
  if (!integer(leaseSeconds, 1)) throw new TypeError("Lease duration must be a positive integer");
  const claim = requireLiveClaim(snapshot, taskId, owner, now);
  const current = toDate(now);
  const updated = {
    tasks: snapshot.tasks.map((task) => copyTask(task, {})),
    claims: snapshot.claims.map((item) => item.task_id === taskId
      ? { ...item, expires_at: iso(new Date(current.getTime() + leaseSeconds * 1000)) }
      : { ...item }),
  };
  if (!claim) throw new TypeError("A current, unexpired claim by this owner is required");
  validateSnapshot(updated);
  return updated;
}

export function checkpointClaim(snapshot, taskId, owner, checkpoint, now) {
  requireLiveClaim(snapshot, taskId, owner, now);
  if (!nonEmpty(checkpoint)) throw new TypeError("A non-empty verified checkpoint is required");
  const updated = {
    tasks: snapshot.tasks.map((task) => task.task_id === taskId
      ? copyTask(task, { checkpoint: checkpoint.slice(0, 1000) })
      : copyTask(task, {})),
    claims: snapshot.claims.map((claim) => ({ ...claim })),
  };
  validateSnapshot(updated);
  return updated;
}

export function finishTask(snapshot, taskId, owner, now, success, error = "") {
  requireLiveClaim(snapshot, taskId, owner, now);
  if (typeof success !== "boolean") throw new TypeError("Task outcome must be boolean");
  const updated = {
    tasks: snapshot.tasks.map((task) => task.task_id === taskId
      ? copyTask(task, {
        status: success ? "completed" : "failed",
        owner: null,
        last_error: success ? "" : ((isString(error) && error) ? error.slice(0, 1000) : "Task failed"),
      })
      : copyTask(task, {})),
    claims: snapshot.claims.filter((claim) => claim.task_id !== taskId).map((claim) => ({ ...claim })),
  };
  validateSnapshot(updated);
  return updated;
}

export async function mutateSnapshot(store, mutation, { maxAttempts = 8 } = {}) {
  if (!store || typeof store.load !== "function" || typeof store.save !== "function") {
    throw new TypeError("A ledger store with load and save methods is required");
  }
  if (typeof mutation !== "function") throw new TypeError("A pure ledger mutation callback is required");
  if (!integer(maxAttempts, 1)) throw new TypeError("Ledger mutation retry count must be a positive integer");
  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    const version = await store.load();
    if (!version || !nonEmpty(version.blobSha)) throw new LedgerTransportError("Ledger load omitted its blob SHA");
    validateSnapshot(version.snapshot);
    deepFreeze(version.snapshot);
    const result = mutation(version.snapshot);
    if (!isRecord(result) || !own(result, "snapshot") || !own(result, "value")) {
      throw new TypeError("Ledger mutation must return { snapshot, value }");
    }
    validateSnapshot(result.snapshot);
    if (encodeSnapshot(result.snapshot) === encodeSnapshot(version.snapshot)) {
      return { version, value: result.value, changed: false };
    }
    try {
      const saved = await store.save(result.snapshot, version.blobSha);
      return { version: saved, value: result.value, changed: true };
    } catch (error) {
      if (!(error instanceof LedgerConflictError)) throw error;
      if (attempt + 1 >= maxAttempts) throw error;
      // Re-run the pure mutation against the latest snapshot. Never replay a stale blob.
    }
  }
  throw new LedgerConflictError("Ledger mutation retry budget exhausted");
}

function encodeBase64(text) {
  const bytes = new TextEncoder().encode(text);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}
function decodeBase64(value) {
  const binary = atob(value.replace(/\s/g, ""));
  const bytes = Uint8Array.from(binary, (char) => char.charCodeAt(0));
  return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
}

export class GitHubContentsLedgerStore {
  constructor({ token, fetchImpl = globalThis.fetch, repository = DEFAULT_LEDGER_REPOSITORY,
    branch = DEFAULT_LEDGER_BRANCH, path = DEFAULT_LEDGER_PATH, timeoutMs = 20_000 } = {}) {
    if (repository !== DEFAULT_LEDGER_REPOSITORY) {
      throw new TypeError("Ledger writes are restricted to the central autonomous-agent repository");
    }
    if (!nonEmpty(token)) throw new TypeError("A GitHub ledger token is required");
    if (typeof fetchImpl !== "function") throw new TypeError("A fetch implementation is required");
    if (!nonEmpty(branch) || branch.includes("/")) throw new TypeError("A valid ledger branch is required");
    if (!nonEmpty(path) || path.startsWith("/") || path.split("/").includes("..")) {
      throw new TypeError("Ledger path must be a safe repository-relative path");
    }
    if (!integer(timeoutMs, 1)) throw new TypeError("Ledger timeout must be a positive integer");
    this.token = token;
    this.fetchImpl = fetchImpl;
    this.repository = repository;
    this.branch = branch;
    this.path = path;
    this.timeoutMs = timeoutMs;
  }

  endpoint() {
    const [owner, name] = this.repository.split("/");
    return "https://api.github.com/repos/" + encodeURIComponent(owner) + "/" +
      encodeURIComponent(name) + "/contents/" +
      this.path.split("/").map(encodeURIComponent).join("/");
  }

  async request(method, body) {
    const url = new URL(this.endpoint());
    if (method === "GET") url.searchParams.set("ref", this.branch);
    let response;
    try {
      response = await this.fetchImpl(url, {
        method,
        headers: {
          Authorization: "Bearer " + this.token,
          Accept: "application/vnd.github+json",
          "X-GitHub-Api-Version": "2022-11-28",
          "User-Agent": "OpenFooty-JavaScript-Agent-Ledger",
          ...(body ? { "Content-Type": "application/json" } : {}),
        },
        ...(body ? { body: JSON.stringify(body) } : {}),
        signal: AbortSignal.timeout(this.timeoutMs),
      });
    } catch (error) {
      throw new LedgerTransportError("GitHub ledger request failed before a response was received", { cause: error });
    }
    if (response.status === 409) throw new LedgerConflictError();
    if (response.status === 403 || response.status === 429) {
      let errorText = "";
      try { errorText = (await response.clone().text()).toLowerCase(); } catch { /* classification remains fail-closed */ }
      const retryAfter = Number(response.headers?.get?.("retry-after"));
      const remaining = response.headers?.get?.("x-ratelimit-remaining");
      if (response.status === 429 || remaining === "0" ||
          errorText.includes("secondary rate limit") || errorText.includes("rate limit exceeded")) {
        const reset = Number(response.headers?.get?.("x-ratelimit-reset"));
        const delay = Number.isFinite(retryAfter) && retryAfter > 0
          ? retryAfter * 1000
          : (Number.isFinite(reset) && reset > 0 ? Math.max(0, reset * 1000 - Date.now()) : 60_000);
        throw new LedgerRateLimitError(delay);
      }
      throw new LedgerAccessError("GitHub denied ledger access (HTTP 403)");
    }
    if ([401, 404].includes(response.status)) {
      throw new LedgerAccessError("GitHub denied ledger access (HTTP " + response.status + ")");
    }
    if (response.status === 422) throw new LedgerStoreError("GitHub rejected the ledger update (HTTP 422)");
    if (!response.ok) throw new LedgerTransportError("GitHub ledger request failed (HTTP " + response.status + ")");
    try { return await response.json(); }
    catch (error) { throw new LedgerTransportError("GitHub returned invalid JSON", { cause: error }); }
  }

  async load() {
    const payload = await this.request("GET");
    if (payload?.type !== "file" || !nonEmpty(payload.content) || !nonEmpty(payload.sha)) {
      throw new LedgerTransportError("Ledger path is not a regular file or omitted its blob SHA");
    }
    let snapshot;
    try { snapshot = decodeSnapshot(decodeBase64(payload.content)); }
    catch (error) { throw new LedgerStoreError("Stored task ledger failed structural validation", { cause: error }); }
    const commitSha = payload.commit?.sha ?? null;
    if (commitSha !== null && !nonEmpty(commitSha)) throw new LedgerTransportError("GitHub returned an invalid commit SHA");
    return { snapshot, blobSha: payload.sha, commitSha, branch: this.branch, path: this.path };
  }

  async save(snapshot, expectedBlobSha) {
    if (!nonEmpty(expectedBlobSha)) throw new TypeError("An expected blob SHA from a prior load is required");
    const raw = encodeSnapshot(snapshot);
    const body = {
      message: "Update durable OpenFooty agent task ledger",
      content: encodeBase64(raw),
      sha: expectedBlobSha,
      branch: this.branch,
    };
    let payload;
    try {
      payload = await this.request("PUT", body);
    } catch (error) {
      if (!(error instanceof LedgerTransportError) || error instanceof LedgerRateLimitError) throw error;
      // The PUT may have committed before the connection failed. Confirm by reading
      // the current blob; never blindly replay a possibly successful write.
      let latest;
      try { latest = await this.load(); }
      catch { throw new LedgerTransportError("Ledger write outcome is unknown; a safe read-after-write check also failed"); }
      if (encodeSnapshot(latest.snapshot) === raw) return latest;
      throw new LedgerConflictError("Ledger write outcome was ambiguous and the latest snapshot differs; reload and reconcile");
    }
    const blobSha = payload?.content?.sha;
    const commitSha = payload?.commit?.sha;
    if (!nonEmpty(blobSha) || !nonEmpty(commitSha)) {
      throw new LedgerTransportError("GitHub save response omitted new ledger version identifiers");
    }
    return { snapshot, blobSha, commitSha, branch: this.branch, path: this.path };
  }
}
