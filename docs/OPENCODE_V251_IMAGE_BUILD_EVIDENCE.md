# OpenCode v2.5.1 image build evidence

**Status:** image build and static artifact inspection complete. This does not authorize OpenCode execution, hosted inference, provider routing, production dispatch, or workforce expansion.

## Build provenance

- Workflow: [Build disposable OpenCode v2.5.1 evaluation image](../.github/workflows/build-opencode-v251-image.yml)
- Run: [GitHub Actions run #1](https://github.com/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/actions/runs/48534662219)
- Workflow run ID: `48534662219`
- Build commit: `cb0d8d81ea340ef48f3d0dfe2f4f6a54bf5f7fee`
- Result: successful; all six job steps completed successfully, including release authentication, OCI build, artifact upload, and cleanup.
- Both required manual inputs were true: `confirm_artifact_build` and `confirm_no_provider_calls`.
- The workflow made no hosted inference/provider calls, did not execute the OpenCode binary, and did not publish an image.

## Downloaded artifact

- Artifact: `opencode-v2.5.1-disposable-evaluation-image`
- GitHub artifact ID: `16400062900`
- Retention expiry: 17 December 2026
- GitHub-reported artifact digest: `sha256:81795528e3a519e2d067ced891eb4b954a95d982bd2ff6298d3bfa4f8979d3d6`
- Downloaded ZIP size: 181,684,301 bytes
- Independently calculated ZIP SHA-256: `81795528e3a519e2d067ced891eb4b954a95d982bd2ff6298d3bfa4f8979d3d6` (matches GitHub).
- ZIP integrity test: passed.
- Contents: `opencode-v2.5.1.oci.tar`, `build-metadata.json`, `build-record.txt`, and `SHA256SUMS`.

## Immutable image identity

- Platform: `linux/amd64`
- OCI image manifest digest: `sha256:2e714d7ce8fd678195ff90e23a4b7a0c65fa43de076d6b213d0513780fc954d0`
- OCI archive size: 184,336,384 bytes
- OCI archive SHA-256: `ae8ec55d15306ab319dc361519cd07d0328256920cf9764a300e2900a179635e`
- The OCI archive checksum matches the included `SHA256SUMS` record.
- Every SHA-256-addressed OCI blob was independently re-hashed; no digest mismatches were found.
- OpenCode executable extracted from the image layer: 274,344,112 bytes; SHA-256 `68a16c6e3c1ee6d1872bfdc8d5f42aeedfed863cfff3fc4a69e895678d9e025b`.
- Pinned base image: `python:3.12.16-slim-bookworm`, `linux/amd64`, manifest digest `sha256:1475c4f5b6bcb7d35e57661d6f5d7429ec4041275633c15f2b49350ac898276d`.
- Pinned OpenCode v2.5.1 release archive SHA-256: `44fb9fb3de611c98ea42a1f5b5fc016952044f69afafd392b86f867b64291def`.

## SBOM and SLSA provenance

The OCI image index contains a separate attestation manifest whose subject is the runnable image manifest above.

- SPDX SBOM predicate: `https://spdx.dev/Document`
- SBOM inventory: 114 packages and 3,233 files.
- SLSA provenance predicate: `https://slsa.dev/provenance/v1`
- BuildKit provenance records the digest-pinned Python base image and the BuildKit Syft scanner as resolved dependencies.
- The provenance subject matches runnable image manifest `sha256:77aa3907610b44b12c4d492766013125a3d33d77979088435189c62e952b4192`, which is the linux/amd64 manifest referenced by the top-level image index.
- The OCI archive, both attestation payloads, image manifest, and config blobs were parsed and their content digests verified.
- Image config inspection confirms `User=65532:65532`, `WorkingDir=/workspace`, entrypoint `/usr/local/bin/opencode`, and `OPENCODE_DISABLE_AUTOUPDATE=true`. No credentials or task checkout are baked into the image.

## Acceptance boundary

**Build gate complete; execution gate open.**

The image is an immutable evaluation artifact only. The next milestone is a separate, deterministic mock-inference acceptance harness. Before any OpenCode execution, that harness must enforce:

1. A disposable synthetic task checkout is the only writable project mount.
2. The OpenCode process and local mock inference server share a container network namespace with external networking disabled; only loopback is reachable.
3. The container runs non-root with read-only root, dropped capabilities, no-new-privileges, bounded CPU/memory/PIDs/time, and forced teardown.
4. No provider credentials, GitHub credentials, host home, Docker socket, MCP servers, plugins, skills, web integrations, remote server, or subagents are present.
5. The mock captures and validates the exact request and returns only a deterministic, bounded tool-call sequence for one harmless edit.
6. The host validates the patch, allowed paths, base SHA, resulting tree, and output limits independently; the existing trusted test executor runs tests.
7. Adversarial cases prove no network egress, secret exposure, host/ledger mutation, path escape, unbounded output, or surviving child process.

A successful mock run will demonstrate only the local request/patch protocol. It will not authorize live model calls, provider allowlist changes, production dispatch, PR/review/merge authority, or replacement of the existing executor. The existing Python executor remains the only enabled patch-execution path.

## Official OpenCode references

- [CLI commands](https://opencode.ai/docs/cli/commands/) — non-interactive `opencode run`, `--format json`, `--agent`, and `--model`.
- [Provider configuration](https://opencode.ai/docs/providers/) — OpenAI-compatible custom provider and `settings.baseURL`.
- [Configuration](https://opencode.ai/docs/config/) — generated config, permissions, and integration controls.

OpenCode's own permission configuration is defense-in-depth, not the security boundary; operating-system/container isolation remains mandatory.
