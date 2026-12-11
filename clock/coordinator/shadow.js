import { decodeSnapshot } from "./ledger.js";

const LEDGER_REPOSITORY = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents";
const LEDGER_BRANCH = "agent-ledger";
const LEDGER_PATH = "state/task-ledger.json";
const MAX_RESPONSE_BYTES = 2 * 1024 * 1024;

function decodeBase64Utf8(value) {
  const binary = atob(value.replace(/\s/g, ""));
  const bytes = Uint8Array.from(binary, (character) => character.charCodeAt(0));
  return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
}

function summarize(snapshot) {
  const byStatus = Object.fromEntries([
    "queued", "running", "awaiting_review", "blocked", "completed", "failed",
  ].map((status) => [status, 0]));
  for (const task of snapshot.tasks) byStatus[task.status] += 1;
  return Object.freeze({
    status: "ok",
    schema_version: 1,
    task_count: snapshot.tasks.length,
    active_claim_count: snapshot.claims.length,
    by_status: Object.freeze(byStatus),
  });
}

/**
 * Read-only shadow observation of the central ledger.
 * This module deliberately exposes no save/mutate/claim operation.
 */
export async function readLedgerShadow({
  token,
  fetchImpl = globalThis.fetch,
  timeoutMs = 10_000,
} = {}) {
  if (typeof token !== "string" || !token.trim()) {
    return { status: "disabled", reason: "read_token_not_configured" };
  }
  if (typeof fetchImpl !== "function") {
    return { status: "unavailable", reason: "fetch_unavailable" };
  }
  if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 20_000) {
    return { status: "unavailable", reason: "timeout_configuration_invalid" };
  }

  const url = new URL(
    "https://api.github.com/repos/" + LEDGER_REPOSITORY + "/contents/" +
    LEDGER_PATH.split("/").map(encodeURIComponent).join("/"),
  );
  url.searchParams.set("ref", LEDGER_BRANCH);

  let response;
  try {
    response = await fetchImpl(url, {
      method: "GET",
      headers: {
        Authorization: "Bearer " + token.trim(),
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "OpenFooty-Ledger-Shadow-Reader",
      },
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch {
    return { status: "unavailable", reason: "transport_error" };
  }

  if (response.status === 403 || response.status === 429) {
    const remaining = response.headers?.get?.("x-ratelimit-remaining");
    return {
      status: "unavailable",
      reason: response.status === 429 || remaining === "0" ? "rate_limited" : "access_denied",
    };
  }
  if (response.status === 401 || response.status === 404) {
    return { status: "unavailable", reason: "ledger_access_unavailable" };
  }
  if (!response.ok) {
    return { status: "unavailable", reason: "http_error_" + response.status };
  }

  let payload;
  try {
    const raw = await response.text();
    if (raw.length > MAX_RESPONSE_BYTES) {
      return { status: "unavailable", reason: "response_too_large" };
    }
    payload = JSON.parse(raw);
  } catch {
    return { status: "unavailable", reason: "invalid_api_response" };
  }

  if (payload?.type !== "file" || payload.encoding !== "base64" ||
      typeof payload.content !== "string" || !payload.content.trim()) {
    return { status: "unavailable", reason: "ledger_file_missing_or_invalid" };
  }

  try {
    const snapshot = decodeSnapshot(decodeBase64Utf8(payload.content));
    return summarize(snapshot);
  } catch {
    return { status: "unavailable", reason: "ledger_schema_invalid" };
  }
}
