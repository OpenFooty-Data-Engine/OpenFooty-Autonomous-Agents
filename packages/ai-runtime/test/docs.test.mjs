import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const ENV_PREFIXES = /^(AI_|CLOUDFLARE_|GEMINI_|NVIDIA_)/;

async function sources() {
  const dir = join(root, "src");
  const names = await readdir(dir);
  return Promise.all(names.map((name) => readFile(join(dir, name), "utf8")));
}

test("every variable the sidecar reads is documented in the README", async () => {
  const readme = await readFile(join(root, "README.md"), "utf8");
  const mentioned = new Set((await sources()).join("\n").match(/\b[A-Z][A-Z0-9_]{3,}\b/g) ?? []);
  const undocumented = [...mentioned].filter((name) => ENV_PREFIXES.test(name) && !readme.includes(name));
  assert.deepEqual(undocumented, []);
});

test("the README documents the sidecar gate and the provider credentials separately", async () => {
  const readme = await readFile(join(root, "README.md"), "utf8");
  for (const name of ["AI_SDK_ZERO_COST_CONFIRMED", "AI_SDK_ALLOWED_MODELS", "AI_GATEWAY_BASE_URL"]) {
    assert.ok(readme.includes(name), `${name} is missing from the README`);
  }
  assert.match(readme, /belong to the sidecar itself/);
});
