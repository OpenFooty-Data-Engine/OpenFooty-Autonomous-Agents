# Architecture set

Audit and design for turning this repository into a project-independent autonomous
engineering platform. Written against revision `3c8e3c46fb06` on 2026-12-26.

| Document | What it holds |
| --- | --- |
| [current-state-audit.md](current-state-audit.md) | Introduction, baseline evidence (tests, live runs, ledger, issues) and what the repository already does |
| [current-state-audit-components.md](current-state-audit-components.md) | Component-by-component findings (§3) and the duplication register (§4) |
| [current-state-audit-verdict.md](current-state-audit-verdict.md) | What is broken (§5), missing (§6), reusable (§7), needing redesign (§8), shadow work (§9), risk register (§10), verified-vs-unverified register (§11), and what the audit changed about the plan (§12) |
| [target-architecture.md](target-architecture.md) | Design constraints (§1), component map (§2), autonomous control plane (§3) |
| [target-architecture-system.md](target-architecture-system.md) | Repository intelligence (§4), task management (§5), agent workforce and execution backends (§6), model layer (§7), universal repository access (§8) |
| [target-architecture-operations.md](target-architecture-operations.md) | Security boundaries (§9), operator interface (§10), deployment (§11), non-goals (§12), decision table D1–D9 (§13), definition of done (§14) |
| [ai-sdk-integration-plan.md](ai-sdk-integration-plan.md) | AI SDK 7 as a local sidecar behind Python-owned policy: placement, contract, routing, schemas, tests, rollout |
| [migration-checklist.md](migration-checklist.md) | Phased definition of done with the proof each phase must show, acceptance tests, rollback table |

The nine decisions as taken (D1-D9) and the scope of the first implementation unit are
recorded in `docs/architecture/decisions.md`, which lands with that unit rather than with
this set.

Section numbers are the original ones and are not renumbered by the split, so
references such as "§3.9" stay stable across the set.
