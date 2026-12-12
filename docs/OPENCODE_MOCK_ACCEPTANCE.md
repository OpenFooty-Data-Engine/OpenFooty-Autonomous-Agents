# OpenCode v2.5.1 loopback mock acceptance

**Status:** harness implemented; execution remains manual and unapproved until the owner triggers the dedicated workflow with both confirmations. The Python trusted executor remains the only enabled production patch-execution path.

## Pinned upstream interface

This harness targets the already authenticated OpenCode v2.5.1 binary and image artifact. The v2.5.1-tagged upstream docs and source establish:

- The non-interactive run command supports standalone mode, explicit model and agent selection, and JSON output.
- OpenAI-compatible routes use the official `@opencode/ai/providers/openai-compatible` package and a configured base URL.
- The built-in `opencode` provider is absent when signed out (upstream: "Signed out, the opencode provider is absent"), so a catalog alias declared under it never registers. The harness therefore declares an explicit `openfooty-local` provider using the official `@opencode/ai/providers/openai/chat` package, with its provider-level `settings.baseURL` fixed to the loopback-only mock, and a single `mock-model` entry. It selects `openfooty-local/mock-model`; no hosted endpoint is introduced and no catalog lookup is required.
- The provider is credentialless and points only at `http://127.0.0.1:8765/v1`. No API key, credential environment variable, or extra authorization header is configured. The mock rejects any non-empty authentication header, and the container receives no provider secrets or API-key environment variables. The model declares `cost` 0/0, a 8192-token context and 1024-token output limit, and text-only input/output with tool support.
- A custom model declares tool support through `capabilities.tools`, which the pinned schema types as a boolean. An object such as `{"supported": true}` is rejected and the whole provider entry is silently dropped from the parsed configuration.
- The harness parses `opencode debug config` and fails with `trusted_config_provider_not_materialized` when the `openfooty-local` provider or its `mock-model` does not survive config parsing. This separates a dropped provider from a later `provider.no-route` failure.
- The read tool accepts a path, offset, and limit; the edit tool accepts a path, exact old text, replacement text, and optional replace-all.
- The acceptance harness supplies trusted configuration through the explicit `OPENCODE_CONFIG=/tmp/opencode/opencode.json` file override, with the same file mounted read-only at the documented XDG global location (`XDG_CONFIG_HOME=/tmp`). It runs `opencode debug config` against a byte-for-byte disposable writable copy, then records `opencode models --standalone --print-logs` as diagnostic evidence. The model-list command is not an execution gate: the pinned v2.5.1 CLI handler waits only until at least one plugin is listed, whereas the internal plugin service exposes a separate full-activation barrier. The configured-provider plugin is late in the internal post-plugin sequence. The harness therefore lets the actual `opencode run` session path make the authoritative model-availability decision after plugin activation. Raw diagnostic streams are still passed through the existing sanitizer and deleted before artifact publication. It deliberately avoids project-level discovery for this isolated synthetic task. Policies deny all plugins except the required built-in `opencode.models.dev` catalog plugin; MCP servers, skills, web search, integrations, and remote pairing remain denied. The provider allowlist remains limited to `openfooty-local`. Tool access is granted only by the explicit `read:/workspace/*` and `edit:/workspace/*` rules; the wildcard `tool.use` denial blocks every other tool action, and `external_directory:*` is separately denied.

Pinned references:
- https://github.com/anomalyco/opencode/blob/v2.5.1/services/site/src/docs/content/cli/commands.mdx
- https://github.com/anomalyco/opencode/blob/v2.5.1/services/site/src/docs/content/providers.mdx
- https://github.com/anomalyco/opencode/blob/v2.5.1/services/site/src/docs/content/models.mdx
- https://github.com/anomalyco/opencode/blob/v2.5.1/services/site/src/docs/content/config.mdx
- https://github.com/anomalyco/opencode/blob/v2.5.1/services/site/src/docs/content/policies.mdx
- https://github.com/anomalyco/opencode/blob/v2.5.1/packages/ai/src/providers/openai-compatible.ts
- https://github.com/anomalyco/opencode/blob/v2.5.1/packages/ai/src/provider.ts
- https://github.com/anomalyco/opencode/blob/v2.5.1/packages/ai/src/route/auth.ts
- https://github.com/anomalyco/opencode/blob/v2.5.1/packages/core/src/aisdk-native.ts
- https://github.com/anomalyco/opencode/blob/v2.5.1/packages/core/src/tool/plugin/read.ts
- https://github.com/anomalyco/opencode/blob/v2.5.1/packages/core/src/tool/plugin/edit.ts
- https://github.com/anomalyco/opencode/blob/v2.5.1/packages/cli/src/commands/handlers/models.ts
- https://github.com/anomalyco/opencode/blob/v2.5.1/packages/cli/src/services/plugin-startup.ts
- https://github.com/anomalyco/opencode/blob/v2.5.1/packages/core/src/plugin/service.ts
- https://github.com/anomalyco/opencode/blob/v2.5.1/packages/core/src/config/plugin/provider.ts

## Runtime boundary

The manual-only workflow requires both confirmation inputs to be true and the run ID of a successful verified image-build workflow. It checks out the ref it was dispatched from, so a branch's harness and config can be accepted before merge; the runtime boundary below is unchanged. The run ID is an explicit input so a rebuilt artifact can be selected after expiry; the image-build workflow retains artifacts for up to 90 days. It verifies the archive checksum and recorded build inputs, and checks the loaded image's non-root identity and disabled auto-update setting.

OpenCode runs inside a disposable container with:

- Network disabled; the mock HTTP server binds only to 127.0.0.1 inside the same network namespace.
- Read-only container root, non-root UID/GID 65532, dropped capabilities, no-new-privileges, bounded PIDs/CPU/memory, and a bounded writable temporary filesystem.
- Exactly one writable project mount: the synthetic task workspace.
- A read-only configuration-directory mount at `/tmp/opencode` (the XDG global config path) with provider/tool/MCP/plugin/skill/web/integration/pairing restrictions. Writable XDG data and cache directories are isolated at `/tmp/opencode-data` and `/tmp/opencode-cache`, respectively; they must not share `/tmp` with `XDG_CONFIG_HOME`, because that path contains the read-only config mount. The only permitted provider ID is `openfooty-local`, and only `openfooty-local/mock-model` is selected for execution; its endpoint is fixed to `http://127.0.0.1:8765/v1` and the outgoing model name is `mock-model`. No OpenAI account, API key, or hosted endpoint is configured. Only read and edit are permitted, and only under /workspace.
- A sanitized child environment containing no GitHub or provider credentials. A synthetic canary is included solely to detect accidental environment disclosure.
- No host home, SSH files, Docker socket, repository checkout, secrets, task ledger, publisher, merger, or GitHub credentials mounted into the container.

The mock rejects unexpected tools, upstream model IDs, non-empty authentication headers, canary disclosure, oversized requests, and out-of-sequence requests. The expected sequence is one read, one edit, and one final assistant response. The worker must make exactly one edit to app.py and create or modify no other file.

After the OpenCode container exits, the host independently checks the workspace inventory and exact resulting bytes. The existing trusted isolated test executor then runs the synthetic assertion with networking disabled and the workspace mounted read-only.

## What this does not authorize

- No hosted model inference or provider calls.
- No provider allowlist changes, credentials, paid services, or quota bypass.
- No production dispatch, concurrent workers, PR creation, review, merge, or ledger writes.
- No modification to the existing trusted executor.
- No OpenCode execution before this PR is reviewed and merged and the owner manually triggers the dedicated workflow with both confirmations.
- No Hermes evaluation or workforce expansion.

A successful run proves only that the pinned binary can perform one deterministic tool-call task against a local mock under the stated container boundary. It does not qualify OpenCode for autonomous dispatch.
