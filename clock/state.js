export const CLOCK_SCHEMA_VERSION = 1;
export const DEFAULT_INTERVAL_MS = 5 * 60 * 1000;
export const DEFAULT_LEASE_MS = 30 * 1000;
export const DEFAULT_MAX_ATTEMPTS = 6;
export const DEFAULT_RETRY_BASE_MS = 30 * 1000;
export const DEFAULT_RETRY_MAX_MS = 15 * 60 * 1000;

export function createInitialClockState() {
  return {
    schema_version: CLOCK_SCHEMA_VERSION,
    last_slot_ms: 0,
    last_tick_id: "",
    status: "idle",
    attempts: 0,
    lease_owner: "",
    lease_expires_ms: 0,
    retry_after_ms: 0,
    missed_slots: 0,
    last_tick_at_ms: 0,
    last_success_at_ms: 0,
    last_error_code: "",
  };
}

function validTimestamp(value) {
  return Number.isSafeInteger(value) && value > 0;
}

function validateState(state) {
  const statuses = new Set([
    "idle", "claimed", "retry_wait", "accepted", "shadow", "blocked",
  ]);
  const numericFields = [
    "last_slot_ms", "attempts", "lease_expires_ms", "retry_after_ms",
    "missed_slots", "last_tick_at_ms", "last_success_at_ms",
  ];
  if (
    !state ||
    state.schema_version !== CLOCK_SCHEMA_VERSION ||
    !statuses.has(state.status) ||
    numericFields.some((field) =>
      !Number.isSafeInteger(state[field]) || state[field] < 0
    ) ||
    typeof state.last_tick_id !== "string" ||
    typeof state.lease_owner !== "string" ||
    typeof state.last_error_code !== "string" ||
    (state.status !== "idle" && !state.last_tick_id) ||
    (state.status === "claimed" && (
      state.lease_owner !== state.last_tick_id || state.lease_expires_ms === 0
    )) ||
    (state.status === "retry_wait" && state.retry_after_ms === 0)
  ) {
    throw new TypeError("Clock state is malformed or uses an unsupported schema");
  }
}

export function claimDueTick(
  currentState,
  scheduledTime,
  now,
  {
    intervalMs = DEFAULT_INTERVAL_MS,
    leaseMs = DEFAULT_LEASE_MS,
  } = {},
) {
  validateState(currentState);
  if (!validTimestamp(scheduledTime) || !validTimestamp(now)) {
    throw new TypeError("Scheduled time and current time must be positive integer timestamps");
  }
  if (!Number.isSafeInteger(intervalMs) || intervalMs < 60_000) {
    throw new TypeError("Clock interval must be an integer of at least one minute");
  }
  if (!Number.isSafeInteger(leaseMs) || leaseMs < 1_000) {
    throw new TypeError("Clock lease must be an integer of at least one second");
  }

  const state = { ...currentState };

  if (state.status === "blocked") {
    return { action: "blocked", tickId: state.last_tick_id, state };
  }

  if (state.status === "claimed" && state.lease_expires_ms > now) {
    return { action: "busy", tickId: state.last_tick_id, state };
  }

  if (state.status === "retry_wait" && state.retry_after_ms > now) {
    return { action: "retry_not_due", tickId: state.last_tick_id, state };
  }

  // An interrupted or deferred dispatch is retried with the same idempotency key.
  if (
    (state.status === "claimed" && state.lease_expires_ms <= now) ||
    (state.status === "retry_wait" && state.retry_after_ms <= now)
  ) {
    state.status = "claimed";
    state.lease_owner = state.last_tick_id;
    state.lease_expires_ms = now + leaseMs;
    state.retry_after_ms = 0;
    state.last_tick_at_ms = now;
    return { action: "retry", tickId: state.last_tick_id, state };
  }

  const slot = Math.floor(scheduledTime / intervalMs) * intervalMs;
  if (slot <= state.last_slot_ms) {
    return { action: "duplicate", tickId: state.last_tick_id, state };
  }

  const skipped = state.last_slot_ms === 0
    ? 0
    : Math.max(0, Math.floor((slot - state.last_slot_ms) / intervalMs) - 1);
  const tickId = `sandbox-clock:${new Date(slot).toISOString()}`;

  state.last_slot_ms = slot;
  state.last_tick_id = tickId;
  state.status = "claimed";
  state.attempts = 0;
  state.lease_owner = tickId;
  state.lease_expires_ms = now + leaseMs;
  state.retry_after_ms = 0;
  state.missed_slots += skipped;
  state.last_tick_at_ms = now;
  state.last_error_code = "";

  return { action: "claimed", tickId, state, missedSlots: skipped };
}

export function settleTick(
  currentState,
  tickId,
  outcome,
  now,
  {
    maxAttempts = DEFAULT_MAX_ATTEMPTS,
    retryBaseMs = DEFAULT_RETRY_BASE_MS,
    retryMaxMs = DEFAULT_RETRY_MAX_MS,
  } = {},
) {
  validateState(currentState);
  if (
    typeof tickId !== "string" ||
    !tickId ||
    currentState.last_tick_id !== tickId ||
    currentState.status !== "claimed" ||
    !validTimestamp(now)
  ) {
    throw new Error("Clock settlement does not match the active tick claim");
  }
  if (
    !outcome ||
    typeof outcome.ok !== "boolean" ||
    typeof outcome.shadow !== "boolean"
  ) {
    throw new TypeError("Clock outcome must explicitly identify success and shadow mode");
  }
  if (
    !Number.isSafeInteger(maxAttempts) || maxAttempts < 1 ||
    !Number.isSafeInteger(retryBaseMs) || retryBaseMs < 1_000 ||
    !Number.isSafeInteger(retryMaxMs) || retryMaxMs < retryBaseMs
  ) {
    throw new TypeError("Clock retry policy is invalid");
  }

  const state = {
    ...currentState,
    lease_owner: "",
    lease_expires_ms: 0,
    retry_after_ms: 0,
  };

  if (outcome.shadow) {
    state.status = "shadow";
    state.attempts = 0;
    state.last_success_at_ms = now;
    state.last_error_code = "";
    return state;
  }

  if (outcome.ok) {
    state.status = "accepted";
    state.attempts = 0;
    state.last_success_at_ms = now;
    state.last_error_code = "";
    return state;
  }

  state.attempts += 1;
  state.last_error_code = typeof outcome.errorCode === "string"
    ? outcome.errorCode.slice(0, 80)
    : "dispatch_failed";

  if (state.attempts >= maxAttempts) {
    state.status = "blocked";
    return state;
  }

  const delay = Math.min(
    retryMaxMs,
    retryBaseMs * (2 ** Math.max(0, state.attempts - 1)),
  );
  state.status = "retry_wait";
  state.retry_after_ms = now + delay;
  return state;
}
