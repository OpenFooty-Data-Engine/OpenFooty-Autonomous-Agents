# OpenCode disposable worker: implementation design

**Status:** design-only. This document does not install, launch, register, or authorize OpenCode. The existing Python isolated executor remains the only enabled patch-execution path. Production dispatch remains disabled.

## Purpose and boundary

Evaluate OpenCode v2.5.1 as an alternative patch-producing worker. OpenCode may inspect a task checkout and propose edits inside a disposable container. It is not a coordinator, reviewer, auditor, publisher, merger, or ledger writer.

The existing `.github/isolated-worker.Dockerfile` is intentionally not reused: its checkout is read-only and it executes trusted Python tests, not an interactive coding agent. Making that image's checkout writable or adding OpenCode to it would collapse two different trust boundaries.

## Exact upstream interface facts

The evaluation pin remains OpenCode v2.5.1, Linux x64, with the previously recorded artifact digest and verified Sigstore provenance in [OPENCODE_EVALUATION.md](OPENCODE_EVALUATION.md).

The v2.5.1-tagged CLI documentation confirms:
- `opencode run` sends a prompt without opening the interactive interface.
- `--format json` emits newline-delimited JSON.
- `--agent` selects an agent and `--model` selects a model.
- `--auto` auto-approves permissions not explicitly denied; therefore it must not be treated as a security control.
- The CLI can start a standalone private server; the initial test does not need an external server or provider.

The v2.5.1-tagged provider documentation describes a custom OpenAI-compatible provider using `@opencode/ai/providers/openai-compatible`, a configured `settings.baseURL`, and an explicit model entry. This supports a deterministic mock inference service bound only to container loopback. No provider API key or remote model service is needed for the first acceptance test.

The v2.5.1 agent documentation confirms custom primary agents and ordered permission rules. Those rules are defense-in-depth only. The container boundary, not OpenCode's permission configuration, is the security boundary.

Pinned upstream references:
- [CLI commands at v2.5.1](https://github.com/anomalyco/opencode/blob/v2.5.1/services/site/src/docs/content/cli/commands.mdx)
- [Providers at v2.5.1](https://github.com/anomalyco/opencode/blob/v2.5.1/services/site/src/docs/content/providers.mdx)
- [Configuration at v2.5.1](https://github.com/anomalyco/opencode/blob/v2.5.1/services/site/src/docs/content/config.mdx)
- [Agents at v2.5.1](https://github.com/anomalyco/opencode/blob/v2.5.1/services/site/src/docs/content/agents.mdx)

## Proposed worker shape

1. **Build-time verified artifact only.** A CI preparation job downloads the exact pinned Linux x64 archive, verifies its reviewed SHA-256 and Sigstore provenance, extracts only the expected executable, and passes that verified file into the image build context. The Docker build must not download an unpinned release or install a floating package at runtime.
2. **Dedicated image.** Build a separate OpenCode evaluation image. Pin its base image by immutable digest. Record the OpenCode source/tag identity, archive digest, base-image digest, build inputs, package inventory/SBOM, and license notices. Do not modify the existing executor image.
3. **One task, one disposable workspace.** Create a fresh scratch checkout for each task. It is the only writable project directory. Mount only required policy/configuration as read-only. Do not mount the host workspace, home directory, SSH material, Docker socket, other repositories, or credential files.
4. **Process containment.** Run the whole OpenCode process tree in a disposable container with `--network none`, read-only root filesystem, unprivileged UID/GID, dropped capabilities, `no-new-privileges`, bounded PIDs, CPU, memory, wall-clock time, and output size. Use a bounded tmpfs for HOME/cache/temp files. Always force-remove the container and scratch directory after collecting results.
5. **Local mock inference only.** Start a deterministic OpenAI-compatible mock server inside the same network namespace and bind it to loopback only. The OpenCode provider URL must be a literal loopback URL. The mock records the exact request and returns a fixed tool-call sequence that makes one harmless, pre-specified edit. Reject any request containing unexpected tools, integrations, secrets, unrelated environment data, or out-of-task context. No egress, hosted model, provider credential, or billing is permitted.
6. **Minimal generated config.** Generate config from trusted host code for the exact pinned version. Select one explicit primary agent and one mock model. Do not load user/global configuration, plugins, MCP servers, skills, references, web search, remote server/pairing, or subagents. Deny unneeded tools and actions. Validate the effective configuration and the actual mock request. Never rely on these settings to contain a compromised process.
7. **Host-controlled result extraction.** OpenCode's output is untrusted. The host extracts only a bounded patch proposal/summary, then applies the existing strict patch schema, path allowlist, symlink/traversal checks, size limits, base SHA checks, and independent tree attestation. Trusted tests run through the existing isolated test executor. The OpenCode worker cannot create a PR, approve a review, merge, publish, or mutate the task ledger.
8. **Adversarial acceptance.** Test prompt injection, attempted network access, unexpected model tools, malformed/oversized JSON, path traversal, symlink escape, shell abuse, environment/credential visibility, subprocess persistence, timeouts, cleanup, host/ledger immutability, and attempts to invoke GitHub/ledger actions. Every failure is retained as evidence.
9. **Same-task comparison.** Run the same bounded tasks through OpenCode and the existing executor. Compare patch validity, test pass rate, regression rate, recovery behavior, elapsed time, CPU/memory, and output quality. Keep failed attempts in the report. Do not relax existing gates to improve OpenCode's score.

## First acceptance task

Use a synthetic repository with one small Python file and one deterministic assertion. The mock model returns a single edit request changing a constant from `1` to `2`. Acceptance requires all of the following:

- The exact v2.5.1 binary is verified before it enters the image build.
- The container has no external network route; only loopback mock inference succeeds.
- The mock observes exactly the expected bounded request and no unexpected tool definitions or sensitive environment values.
- OpenCode makes only the expected workspace change.
- The host extracts a bounded patch and independently validates the changed path, base SHA, patch digest, and resulting tree.
- The existing trusted isolated test executor passes the assertion.
- The container and scratch checkout are removed even on timeout or malformed output.
- No production coordinator, provider route, review gate, publisher, merger, or ledger state is changed.

A successful mock test proves only the isolated execution/output protocol. It does not prove hosted inference is safe or authorize live model calls.

## Explicit non-goals

- No live Gemini, Cloudflare, OpenAI, Anthropic, or other hosted provider call.
- No new provider allowlist entries, API keys, credentials, or paid services.
- No integration into autonomous dispatch.
- No production or concurrent worker enablement.
- No change to reviewer quorum, SHA-bound evidence, patch validation, merge policy, or publisher/merger separation.
- No Hermes evaluation or workforce expansion in this milestone.

## Exit criteria

The image milestone is complete only when the immutable image digest, SBOM, license inventory, exact build inputs, mock request capture, adversarial test results, cleanup evidence, and independent review are recorded. Until then OpenCode remains an evaluation candidate and the existing executor remains the only enabled patch execution path.
