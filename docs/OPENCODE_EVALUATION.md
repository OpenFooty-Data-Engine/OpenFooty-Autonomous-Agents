# OpenCode isolated-executor evaluation preflight

**Status:** research and provenance record only. This document does not integrate, launch, or authorize OpenCode. The existing executor remains the only enabled patch-execution path.

## Upstream pin and provenance

Verified against the upstream GitHub repository and release metadata on 10 December 2026:

- Source: https://github.com/anomalyco/opencode
- Release: [v2.5.1](https://github.com/anomalyco/opencode/releases/tag/v2.5.1), published 9 December 2026; latest stable release observed during this preflight.
- Immutable release tag resolves to commit: `d98c6c183c72d0f9aa66108721b2a27c04936df2`.
- Upstream `package.json`: version `2.5.1`, license `MIT`, package manager `bun@1.4.4`.
- Upstream `LICENSE`: MIT License, copyright 2025 opencode.
- Upstream `bun.lock` at tag `v2.5.1`: Git blob SHA `de3168dd6d5dcfb36d46cabc09488cbdff6cf304`. This pins the dependency lockfile identity; a future build must still verify the fetched lockfile and record the complete build/SBOM output.
- Linux x64 release artifact: [opencode-linux-x64.tar.gz](https://github.com/anomalyco/opencode/releases/download/v2.5.1/opencode-linux-x64.tar.gz), 134,247,627 bytes; GitHub release metadata reports SHA-256 `44fb9fb3de611c98ea42a1f5b5fc016952044f69afafd392b86f867b64291def`.
- Upstream checksum manifest: [SHA256SUMS](https://github.com/anomalyco/opencode/releases/download/v2.5.1/SHA256SUMS). A build must independently verify the selected archive against both the release asset digest and the manifest before adding it to an image.

Do not use a floating `latest` tag, an unpinned package install, or a mutable branch as the runtime source. If a newer stable release appears, treat it as a new evaluation pin and repeat provenance/security review rather than silently updating this one.

## Security finding: OpenCode is not its own sandbox

The upstream [security threat model](https://github.com/anomalyco/opencode/security) explicitly says OpenCode does not sandbox the agent. Its permission system is a user-awareness/confirmation feature, not a security boundary; upstream recommends Docker or a VM for true isolation.

The [permissions documentation](https://opencode.ai/docs/permissions/) describes per-agent allow/deny/ask rules, including ordered rules where the last matching rule wins. The [policies documentation](https://opencode.ai/docs/policies/) describes hard-deny configuration policies that tighten permissions. These are useful defense-in-depth, but neither replaces OS/container isolation. A malformed, missing, or unexpectedly merged configuration must not expose the host.

## Existing worker boundary: what can and cannot be reused

The current `.github/isolated-worker.Dockerfile` and `openfooty_agents/execution/isolated_worker.py` provide a useful hardened test boundary: no network, read-only root, read-only checkout and policy mounts, unprivileged UID, dropped Linux capabilities, no-new-privileges, and CPU/memory/process limits.

However, this is a **test executor**, not a writable coding-agent runtime:

- The prepared checkout is mounted read-only.
- The container runs the trusted Python test harness, not an arbitrary agent process.
- OpenCode and Bun are not installed in the image.
- The worker intentionally receives neither the model proposal nor host credentials/environment.

Do not simply add OpenCode to this image and make the existing checkout writable. A separate, purpose-built OpenCode worker boundary is required.

## Required architecture before implementation

1. **Dedicated pinned image.** Build a separate image from the exact v2.5.1 Linux x64 artifact. Verify its SHA-256 before extraction. Record image digest, build inputs, package inventory/SBOM, license notices, and upstream commit. Do not install or update OpenCode at runtime.
2. **Whole-process containment.** Launch the complete OpenCode process tree inside a disposable container/VM. Keep `--network none`, read-only root, unprivileged UID/GID, dropped capabilities, `no-new-privileges`, process/memory/CPU/time limits, and forced teardown on timeout. Never mount the Docker socket.
3. **Task-only writable area.** Mount only one disposable task scratch checkout as writable. Keep all other mounts absent or read-only. Do not mount the runner workspace, home directory, SSH material, Git credentials, other repositories, or host paths. Put bounded output in a dedicated temporary output mount; destroy the container and scratch area after collection.
4. **No trusted environment.** Pass an explicit minimal environment only. No GitHub read/write token, publisher token, merge token, auditor token, ledger credential, provider API key, or inherited host environment may enter the container. OpenCode must not publish, approve, merge, or mutate the task ledger.
5. **Disable integrations.** Use a generated, validated configuration that disables MCP servers, plugins, browser/web search and fetch, external directories, remote server/pairing, and unneeded tools. Deny provider changes and all unneeded tool actions. Verify the effective configuration in tests. Treat these settings as defense-in-depth, never as containment.
6. **Inference remains a separate design problem.** A network-disabled container cannot directly call a hosted model API. Initial acceptance must use a deterministic local/mock inference endpoint inside the container to test process containment and the output protocol. Do not add network egress or inject provider credentials to make the smoke test pass. Any future host-mediated inference bridge requires its own threat model, bounded IPC protocol, zero-cost routing proof, and explicit review before live use.
7. **Bounded output only.** The only artifact allowed out is a size-limited structured patch proposal and summary. The host must parse it with the existing strict schema, enforce allowed paths and size limits, reject traversal/symlinks/unsupported changes, independently apply and attest the patch, run trusted tests, and preserve exact base/tree SHA evidence. OpenCode output is untrusted data.
8. **Adversarial offline tests.** Cover prompt injection, malformed/oversized output, path traversal, symlink escape, shell abuse, environment/credential visibility, attempted network egress, subprocess escape, timeout/process cleanup, host/ledger immutability, and output-schema violations. Include tests proving that no PR, review, merge, or ledger action can be invoked from the worker.
9. **Same-task comparison.** Compare patch validity, test pass rate, regression rate, time, CPU/memory use, and failure recovery against the existing executor on identical bounded tasks. Keep failed runs in the report; do not relax existing gates to improve the score.

## Acceptance checklist

- [ ] Exact upstream source, release, commit, license, lockfile and artifact checksums are verified during image build.
- [ ] The entire OpenCode process tree is contained; no host process or filesystem escape is possible in the tested threat model.
- [ ] No network egress, secrets, trusted credentials, host paths, Docker socket, or unrelated repository is available.
- [ ] Only a bounded patch proposal can leave the disposable worker.
- [ ] Existing deterministic patch validation and isolated-worker tests remain unchanged and green.
- [ ] Adversarial tests and same-task comparison are recorded.
- [ ] Independent reviewer approves the integration PR's exact head.

Until every item is proven, OpenCode remains an evaluation candidate only. Hermes evaluation, workforce expansion, production dispatch, and any live provider call remain out of scope.
