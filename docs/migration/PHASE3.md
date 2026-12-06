# Phase 3 — policy and profile consolidation

## Centralized in this phase

- A configurable path-access policy with separate app and engine profiles.
- The profiles preserve the existing differences in protected paths, cloud-agent path allowlists, and owner-signoff paths.
- The football prediction app's autonomous-development prompt and strict JSON output schema.
- The prediction-readiness agent mission, permission boundaries, model invariants, activation criteria, and evidence packet contract.
- The app's existing remote-agent setup guide, copied as a source reference.

## Important distinction

The central policy/profile copies do not automatically replace the source repository's imported modules or workflow files. Project-specific adapters still use their local implementations until a separate integration PR switches them to a pinned central package version.

The remote setup guide is retained for migration reference. It documents a staged design and must not be interpreted as proof that all described roles or permissions are currently operational.

## Next migration work

1. Finish extracting the common review/evidence/merge gate logic while parameterizing repository-specific identity and check names.
2. Extract the task coordinator, task ledger, retry/quota diagnosis and provider adapters behind a tested interface.
3. Convert current workflow files into versioned reusable workflows or thin caller wrappers.
4. Validate each project integration independently.
5. Remove duplicate source code only after both project repositories prove the central runtime is being used.
