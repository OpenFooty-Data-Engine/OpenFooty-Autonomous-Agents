import { DurableObject } from "cloudflare:workers";
import {
  DEFAULT_LEDGER_BRANCH,
  GitHubContentsLedgerStore,
  LedgerAccessError,
  LedgerRateLimitError,
  LedgerStoreError,
} from "./coordinator/ledger.js";
import { observeShadowLedger } from "./coordinator/shadow.js";
import {
  claimDueTick,
  createInitialClockState,
  settleTick,
} from "./state.js";

const SANDBOX_REPOSITORY = "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox";
const DEFAULT_INTERVAL_MS = 5 * 60 * 1000;
const DEFAULT_LEASE_MS = 30 * 1000;

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8" },
  });
}

function shadowLedgerErrorCode(error) {
  if (error instanceof LedgerRateLimitError) return "ledger_rate_limited";
  if (error instanceof LedgerAccessError) return "ledger_access_denied";
  if (error instanceof LedgerStoreError) return "ledger_unavailable";
  return "ledger_observation_failed";
}

async function readShadowLedgerObservation(env, now) {
  const observedAt = new Date(now).toISOString();
  const token = (env.CLOCK_LEDGER_READ_TOKEN || "").trim();
  if (!token) {
    return { schema_version: 1, status: "not_configured", observed_at: observedAt };
  }
  try {
    const store = new GitHubContentsLedgerStore({
      token, branch: DEFAULT_LEDGER_BRANCH, readOnly: true,
    });
    return await observeShadowLedger(store, observedAt);
  } catch (error) {
    return {
      schema_version: 1, status: "unavailable", observed_at: observedAt,
      error_code: shadowLedgerErrorCode(error),
    };
  }
}

function hex(bytes) {
  return [...new Uint8Array(bytes)]
    .map((value) => value.toString(16).padStart(2, "0"))
    .join("");
}

async function signPayload(secret, body) {
  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const signature = await crypto.subtle.sign(
    "HMAC",
    key,
    new TextEncoder().encode(body),
  );
  return hex(signature);
}

export class RepositoryClock extends DurableObject {
  async fetch(request) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/health") {
      const state = await this.ctx.storage.get("state") ?? createInitialClockState();
      const storedObservation = await this.ctx.storage.get("last_shadow_observation") ?? null;
      const ledgerObservation = storedObservation ? {
        status: storedObservation.status,
        observed_at: storedObservation.observed_at,
        ledger_task_count: storedObservation.ledger_task_count ?? null,
        sandbox_task_count: storedObservation.sandbox_task_count ?? null,
        sandbox_queued_count: storedObservation.sandbox_queued_count ?? null,
        sandbox_running_count: storedObservation.sandbox_running_count ?? null,
        sandbox_ready_count: Array.isArray(storedObservation.ready_task_ids)
          ? storedObservation.ready_task_ids.length : null,
        error_code: storedObservation.error_code ?? "",
      } : null;
      return json({
        ok: true,
        component: "openfooty-sandbox-clock",
        mode: this.env.CLOCK_MODE || "shadow",
        target_repository: SANDBOX_REPOSITORY,
        ledger_observation: ledgerObservation,
        state,
      });
    }

    if (request.method !== "POST" || url.pathname !== "/tick") {
      return json({ ok: false, error: "not_found" }, 404);
    }

    let event;
    try {
      event = await request.json();
    } catch {
      return json({ ok: false, error: "invalid_tick_event" }, 400);
    }
    const scheduledTime = event?.scheduledTime;
    if (!Number.isSafeInteger(scheduledTime) || scheduledTime <= 0) {
      return json({ ok: false, error: "invalid_scheduled_time" }, 400);
    }
    const now = Date.now();
    const intervalMs = Number(this.env.CLOCK_INTERVAL_MS || DEFAULT_INTERVAL_MS);
    const leaseMs = Number(this.env.CLOCK_LEASE_MS || DEFAULT_LEASE_MS);

    let decision;
    try {
      decision = await this.ctx.blockConcurrencyWhile(async () => {
        const current = await this.ctx.storage.get("state") ?? createInitialClockState();
        const next = claimDueTick(current, scheduledTime, now, {
          intervalMs,
          leaseMs,
        });
        await this.ctx.storage.put("state", next.state);
        return next;
      });
    } catch {
      return json({ ok: false, error: "clock_state_unavailable" }, 503);
    }

    if (!["claimed", "retry"].includes(decision.action)) {
      return json({
        ok: true,
        action: decision.action,
        tick_id: decision.tickId || null,
        state: decision.state,
      });
    }

    const mode = this.env.CLOCK_MODE || "shadow";
    if (mode === "shadow") {
      const observation = await readShadowLedgerObservation(this.env, now);
      try {
        await this.ctx.storage.put("last_shadow_observation", observation);
      } catch {
        // The clock remains shadow-only; failed observation persistence never dispatches work.
      }
      return this.settle(decision.tickId, {
        ok: false,
        shadow: true,
      }, "shadow_tick_recorded");
    }

    if (mode !== "dispatch") {
      return this.settle(decision.tickId, {
        ok: false,
        shadow: false,
        errorCode: "invalid_clock_mode",
      }, "dispatch_configuration_error", 503);
    }

    const endpoint = (this.env.CLOCK_EXECUTOR_URL || "").trim();
    const secret = (this.env.CLOCK_DISPATCH_SECRET || "").trim();
    if (!endpoint || !secret) {
      return this.settle(decision.tickId, {
        ok: false,
        shadow: false,
        errorCode: "executor_endpoint_or_secret_missing",
      }, "dispatch_configuration_error", 503);
    }

    let parsedEndpoint;
    try {
      parsedEndpoint = new URL(endpoint);
      if (parsedEndpoint.protocol !== "https:" || parsedEndpoint.username || parsedEndpoint.password) {
        throw new Error("invalid endpoint");
      }
    } catch {
      return this.settle(decision.tickId, {
        ok: false,
        shadow: false,
        errorCode: "executor_endpoint_invalid",
      }, "dispatch_configuration_error", 503);
    }

    const payload = {
      tick_id: decision.tickId,
      scheduled_at: new Date(decision.state.last_slot_ms).toISOString(),
      target_repository: SANDBOX_REPOSITORY,
      scope: "sandbox-only",
      source: "cloudflare-repository-clock",
    };
    const body = JSON.stringify(payload);

    try {
      const signature = await signPayload(secret, body);
      const response = await fetch(parsedEndpoint.toString(), {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "x-openfooty-tick-id": decision.tickId,
          "x-openfooty-signature": signature,
        },
        body,
        signal: AbortSignal.timeout(20_000),
      });
      if (!response.ok) {
        return this.settle(decision.tickId, {
          ok: false,
          shadow: false,
          errorCode: `executor_http_${response.status}`,
        }, "dispatch_deferred", 503);
      }
      return this.settle(decision.tickId, {
        ok: true,
        shadow: false,
      }, "dispatch_accepted");
    } catch {
      return this.settle(decision.tickId, {
        ok: false,
        shadow: false,
        errorCode: "executor_network_error",
      }, "dispatch_deferred", 503);
    }
  }

  async settle(tickId, outcome, action, status = 200) {
    try {
      const state = await this.ctx.blockConcurrencyWhile(async () => {
        const current = await this.ctx.storage.get("state") ?? createInitialClockState();
        const next = settleTick(current, tickId, outcome, Date.now());
        await this.ctx.storage.put("state", next);
        return next;
      });
      return json({ ok: status < 500, action, tick_id: tickId, state }, status);
    } catch {
      return json({ ok: false, error: "clock_settlement_failed" }, 503);
    }
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/health") {
      const id = env.REPOSITORY_CLOCK.idFromName("sandbox");
      return env.REPOSITORY_CLOCK.get(id).fetch(
        new Request("https://clock.internal/health"),
      );
    }
    return json({ ok: false, error: "not_found" }, 404);
  },

  async scheduled(controller, env) {
    const id = env.REPOSITORY_CLOCK.idFromName("sandbox");
    const response = await env.REPOSITORY_CLOCK.get(id).fetch(
      new Request("https://clock.internal/tick", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          scheduledTime: controller.scheduledTime,
          cron: controller.cron,
        }),
      }),
    );
    if (!response.ok) {
      throw new Error("Repository clock tick did not complete successfully");
    }
  },
};
