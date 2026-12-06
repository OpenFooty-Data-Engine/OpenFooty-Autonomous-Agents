# Private GitHub-backed task ledger

The task ledger is persisted only in this private repository, on the dedicated
`agent-ledger` branch, at `state/task-ledger.json`.

## Storage contract

`GitHubContentsLedgerStore` provides:

- A read operation that decodes and structurally validates the stored snapshot.
- Compare-and-swap writes that require the blob SHA returned by the preceding read.
- Explicit conflict errors for GitHub HTTP 409/422 responses. A conflict is never
  automatically overwritten or blindly retried.
- A fixed private-repository allowlist. The adapter refuses writes to project
  repositories or arbitrary repositories.
- Token loading from `GITHUB_TOKEN` or explicit constructor injection. No token
  is stored in code, configuration, or ledger state.

The GitHub Contents API does not provide a general transaction across multiple
files. Keep the entire ledger in one JSON file so each write is one atomic blob
replacement. Task claims remain lease-based in the ledger model; expired leases
are recovered through the existing bounded retry policy.

## Single-writer requirement

Every production workflow that calls `save()` must use the same GitHub Actions
concurrency group:

```yaml
concurrency:
  group: openfooty-central-task-ledger
  cancel-in-progress: false
```

Only the central private repository may write this branch. Project repositories
may submit task requests through a separately validated handoff, but must not
write the ledger directly. A stale blob SHA causes a conflict and requires a
fresh load and reconciliation.

GitHub Actions concurrency is the runtime serialization boundary; the blob SHA
is the storage-level compare-and-swap guard. Both are required. The adapter is a
storage primitive, not yet a complete agent dispatcher: model calls, task
dispatch, checkpoint orchestration and project-specific handoffs remain separate
integration work.

## Initial state

The dedicated branch and initial empty snapshot are created. Do not reset or
replace the branch to clear tasks. Complete tasks should remain in the ledger
for traceability; any future compaction must preserve audit history separately.
