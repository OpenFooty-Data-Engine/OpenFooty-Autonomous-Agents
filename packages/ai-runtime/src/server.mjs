import { timingSafeEqual } from "node:crypto";
import { createServer as createHttpServer } from "node:http";
import { ContractError, failure, validateRequest } from "./contract.mjs";
import { generateOnce } from "./generate.mjs";

const MAX_BODY_BYTES = 1_000_000;

/**
 * The token is compared in constant time: the sidecar listens on loopback, and a
 * local process should not be able to guess it one byte at a time.
 */
function tokenMatches(header, token) {
  if (typeof header !== "string") return false;
  const provided = Buffer.from(header, "utf8");
  const expected = Buffer.from(`Bearer ${token}`, "utf8");
  return provided.length === expected.length && timingSafeEqual(provided, expected);
}

function send(response, status, body) {
  const payload = JSON.stringify(body);
  response.writeHead(status, {
    "content-type": "application/json",
    "content-length": Buffer.byteLength(payload),
    "cache-control": "no-store",
  });
  response.end(payload);
}

async function readBody(request) {
  const chunks = [];
  let size = 0;
  for await (const chunk of request) {
    size += chunk.length;
    if (size > MAX_BODY_BYTES) throw new ContractError("configuration", "request body is too large");
    chunks.push(chunk);
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch {
    throw new ContractError("configuration", "request body is not JSON");
  }
}

/**
 * The sidecar refuses to spend anything until an operator has confirmed the
 * models are free, and it will not run a model that the caller's allowlist does
 * not name. Both refusals are configuration faults, not provider faults, so a
 * broken allowlist cannot be mistaken for a slow provider and retried forever.
 */
export function createSidecar({
  token,
  allowedModels = [],
  zeroCostConfirmed = false,
  modelFactory,
  sdk,
} = {}) {
  if (typeof token !== "string" || token.length < 16) {
    throw new Error("AI runtime token must be at least 16 characters");
  }
  const allowed = new Set(allowedModels);

  return createHttpServer(async (request, response) => {
    try {
      await handle(request, response);
    } catch (error) {
      // A handler bug must not take the sidecar down; the caller sees a fault.
      if (!response.headersSent) send(response, 500, failure("unknown", String(error)));
      else response.end();
    }
  });

  async function handle(request, response) {
    let pathname;
    try {
      pathname = new URL(request.url ?? "/", "http://127.0.0.1").pathname;
    } catch {
      send(response, 400, failure("configuration", "request target is not a URL"));
      return;
    }
    if (request.method === "GET" && pathname === "/health") {
      send(response, 200, { ok: true });
      return;
    }
    if (pathname !== "/v1/generate") {
      send(response, 404, failure("configuration", "unknown route"));
      return;
    }
    if (request.method !== "POST") {
      send(response, 405, failure("configuration", "use POST"));
      return;
    }
    if (!tokenMatches(request.headers.authorization, token)) {
      send(response, 401, failure("permission", "missing or wrong bearer token"));
      return;
    }
    if (!zeroCostConfirmed) {
      send(response, 403, failure("configuration", "AI_SDK_ZERO_COST_CONFIRMED is not true"));
      return;
    }
    let body;
    try {
      body = validateRequest(await readBody(request));
    } catch (error) {
      if (error instanceof ContractError) {
        send(response, 400, failure(error.kind, error.detail));
        return;
      }
      send(response, 400, failure("unknown", String(error)));
      return;
    }
    const key = `${body.provider}:${body.model}`;
    if (!allowed.has(key)) {
      send(response, 400, failure("configuration", `${key} is not in AI_SDK_ALLOWED_MODELS`));
      return;
    }
    send(response, 200, await generateOnce(body, { modelFactory, sdk }));
  }
}

export async function startSidecar({ env = process.env } = {}) {
  const { loadModelFactory } = await import("./providers.mjs");
  const server = createSidecar({
    token: env.AI_RUNTIME_TOKEN ?? "",
    allowedModels: (env.AI_SDK_ALLOWED_MODELS ?? "").split(",").map((entry) => entry.trim()).filter(Boolean),
    zeroCostConfirmed: (env.AI_SDK_ZERO_COST_CONFIRMED ?? "").toLowerCase() === "true",
    modelFactory: await loadModelFactory({ env }),
  });
  const port = Number(env.AI_RUNTIME_PORT ?? 8791);
  await new Promise((resolve) => server.listen(port, "127.0.0.1", resolve));
  const address = server.address();
  console.log(`ai-runtime listening on http://127.0.0.1:${address.port}`);
  return server;
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const server = await startSidecar();
  for (const signal of ["SIGINT", "SIGTERM"]) {
    process.on(signal, () => server.close(() => process.exit(0)));
  }
}
