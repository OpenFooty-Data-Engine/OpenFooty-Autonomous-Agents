import assert from "node:assert/strict";
import test from "node:test";

import {
  claimDueTick,
  createInitialClockState,
  settleTick,
} from "./state.js";

const interval = 300_000;
const slot1 = Date.UTC(2020, 0, 1, 0, 0, 0);
const slot2 = slot1 + interval;
const slot4 = slot1 + interval * 3;

test("invalid or missing scheduled timestamps are rejected", () => {
  assert.throws(
    () => claimDueTick(createInitialClockState(), undefined, slot1 + 100),
    /positive integer timestamps/,
  );
  assert.throws(
    () => claimDueTick(createInitialClockState(), "300000", slot1 + 100),
    /positive integer timestamps/,
  );
});

test("first scheduled slot is claimed with a deterministic sandbox tick id", () => {
  const result = claimDueTick(createInitialClockState(), slot1, slot1 + 100);
  assert.equal(result.action, "claimed");
  assert.equal(result.tickId, `sandbox-clock:${new Date(slot1).toISOString()}`);
  assert.equal(result.state.status, "claimed");
  assert.equal(result.state.lease_owner, result.tickId);
});

test("replayed slot is idempotently rejected after successful shadow tick", () => {
  const first = claimDueTick(createInitialClockState(), slot1, slot1 + 100);
  const settled = settleTick(first.state, first.tickId, {
    ok: false, shadow: true,
  }, slot1 + 200);
  const replay = claimDueTick(settled, slot1, slot1 + 300);
  assert.equal(replay.action, "duplicate");
  assert.equal(replay.state.last_tick_id, first.tickId);
});

test("a live lease prevents a second clock invocation from claiming work", () => {
  const first = claimDueTick(createInitialClockState(), slot1, slot1 + 100);
  const second = claimDueTick(first.state, slot2, slot1 + 200);
  assert.equal(second.action, "busy");
  assert.equal(second.tickId, first.tickId);
});

test("an expired lease retries the same tick id instead of creating duplicate work", () => {
  const first = claimDueTick(createInitialClockState(), slot1, slot1 + 100, {
    leaseMs: 1_000,
  });
  const retry = claimDueTick(first.state, slot2, slot1 + 1_200, {
    leaseMs: 1_000,
  });
  assert.equal(retry.action, "retry");
  assert.equal(retry.tickId, first.tickId);
});

test("failed dispatches use bounded exponential backoff without advancing the tick", () => {
  const first = claimDueTick(createInitialClockState(), slot1, slot1 + 100);
  const failed = settleTick(first.state, first.tickId, {
    ok: false, shadow: false, errorCode: "executor_unavailable",
  }, slot1 + 200, { maxAttempts: 3, retryBaseMs: 2_000 });
  assert.equal(failed.status, "retry_wait");
  assert.equal(failed.attempts, 1);
  assert.equal(failed.retry_after_ms, slot1 + 2_200);

  const early = claimDueTick(failed, slot2, slot1 + 1_000);
  assert.equal(early.action, "retry_not_due");

  const due = claimDueTick(failed, slot2, slot1 + 2_300);
  assert.equal(due.action, "retry");
  assert.equal(due.tickId, first.tickId);
});

test("exhausted dispatch attempts block safely instead of retrying forever", () => {
  let claim = claimDueTick(createInitialClockState(), slot1, slot1 + 100);
  let state = settleTick(claim.state, claim.tickId, {
    ok: false, shadow: false, errorCode: "temporary_failure",
  }, slot1 + 200, { maxAttempts: 2, retryBaseMs: 1_000 });

  claim = claimDueTick(state, slot2, slot1 + 1_300);
  state = settleTick(claim.state, claim.tickId, {
    ok: false, shadow: false, errorCode: "temporary_failure",
  }, slot1 + 1_400, { maxAttempts: 2, retryBaseMs: 1_000 });

  assert.equal(state.status, "blocked");
  assert.equal(state.attempts, 2);
  assert.equal(claimDueTick(state, slot4, slot1 + 10_000).action, "blocked");
});

test("clock records missed slots without replaying a burst of old work", () => {
  const first = claimDueTick(createInitialClockState(), slot1, slot1 + 100);
  const settled = settleTick(first.state, first.tickId, {
    ok: true, shadow: false,
  }, slot1 + 200);
  const later = claimDueTick(settled, slot4, slot4 + 100);
  assert.equal(later.action, "claimed");
  assert.equal(later.missedSlots, 2);
  assert.equal(later.state.missed_slots, 2);
});

test("settlement rejects stale or mismatched tick ownership", () => {
  const first = claimDueTick(createInitialClockState(), slot1, slot1 + 100);
  assert.throws(() => settleTick(first.state, "another-tick", {
    ok: true, shadow: false,
  }, slot1 + 200), /does not match/);
});
