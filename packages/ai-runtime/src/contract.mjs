/**
 * The sidecar executes one attempt and reports what happened. It never retries,
 * never switches provider, never decides cost: those are policy, and policy
 * lives in Python where the audit trail is written.
 */

/** Must stay identical to FailureKind in openfooty_agents/providers/routing.py. */
export const FAILURE_KINDS = Object.freeze([
  "transient",
  "quota_exhausted",
  "cooldown",
  "configuration",
  "invalid_output",
  "refusal",
  "permission",
  "unknown",
]);

export const MODES = Object.freeze(["text", "object"]);

export class ContractError extends Error {
  constructor(kind, detail) {
    super(detail);
    this.kind = kind;
    this.detail = detail;
  }
}

function requireString(payload, field) {
  const value = payload[field];
  if (typeof value !== "string" || value.trim() === "") {
    throw new ContractError("configuration", `request field ${field} must be a non-empty string`);
  }
  return value;
}

export function validateRequest(payload) {
  if (typeof payload !== "object" || payload === null || Array.isArray(payload)) {
    throw new ContractError("configuration", "request body must be a JSON object");
  }
  const mode = payload.mode ?? "text";
  if (!MODES.includes(mode)) {
    throw new ContractError("configuration", `mode must be one of ${MODES.join(", ")}`);
  }
  const request = {
    provider: requireString(payload, "provider"),
    model: requireString(payload, "model"),
    prompt: requireString(payload, "prompt"),
    mode,
  };
  if (payload.system !== undefined) {
    request.system = requireString(payload, "system");
  }
  if (payload.max_output_tokens !== undefined) {
    const limit = payload.max_output_tokens;
    if (!Number.isInteger(limit) || limit < 1) {
      throw new ContractError("configuration", "max_output_tokens must be a positive integer");
    }
    request.max_output_tokens = limit;
  }
  if (mode === "object") {
    if (typeof payload.schema !== "object" || payload.schema === null) {
      throw new ContractError("configuration", "object mode requires a JSON schema");
    }
    request.schema = payload.schema;
  }
  return request;
}

export function success({ mode, value, text, usage, provider, model }) {
  const body = { ok: true, mode, provider, model };
  if (mode === "object") {
    body.value = value;
  } else {
    body.text = text ?? "";
  }
  body.usage = usage ?? null;
  return body;
}

export function failure(kind, detail) {
  if (!FAILURE_KINDS.includes(kind)) {
    return { ok: false, kind: "unknown", detail };
  }
  return { ok: false, kind, detail };
}

/**
 * A refusal is a model answer, not a transport fault, so it maps to its own
 * kind and is never retried on the same prompt.
 */
export function classifyError(error) {
  const status = Number(error?.statusCode ?? error?.status ?? NaN);
  const message = String(error?.message ?? error ?? "");
  const lowered = message.toLowerCase();
  if (Number.isFinite(status)) {
    if (status === 429) return "quota_exhausted";
    if (status === 401) return "permission";
    if (status === 403) return "permission";
    if (status === 404) return "configuration";
    if (status === 400) {
      if (lowered.includes("safety") || lowered.includes("refus")) return "refusal";
      return "configuration";
    }
    if (status >= 500) return "transient";
  }
  if (lowered.includes("no object generated") || lowered.includes("schema")) {
    return "invalid_output";
  }
  if (lowered.includes("safety") || lowered.includes("refus")) {
    return "refusal";
  }
  if (lowered.includes("rate limit") || lowered.includes("quota")) {
    return "cooldown";
  }
  if (lowered.includes("timeout") || lowered.includes("fetch failed")) {
    return "transient";
  }
  return "unknown";
}
