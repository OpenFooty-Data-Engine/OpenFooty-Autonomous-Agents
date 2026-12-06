# Phase 4 — task coordination primitives

## Added
- Explicit task/work-item schema with approved repository scope and acceptance criteria.
- Deterministic splitting at declared independent work-item boundaries.
- Priority-based ready-task selection with dependency and active-path conflict checks.
- Checkpoint capture and bounded failure handling.
- Transient/invalid-output failures can be retried within the task budget.
- Quota, configuration, permission and unknown failures become BLOCKED rather than entering blind retry loops.

## Deliberate limitations
This is a deterministic scheduling library, not yet a live distributed queue or durable ledger. It does not dispatch agents, write GitHub issues, persist ownership between runners, or claim work is running. Those capabilities require the next integration stage: a durable GitHub-backed task ledger with idempotency, leases/claiming, stale-claim recovery and visible terminal outcomes.

The scheduler is designed to support small batches and prevent two active tasks from owning the same path. It does not infer that arbitrary files can be split safely; callers must declare independent work items and acceptance criteria.
