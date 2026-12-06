# Phase 5 — durable task ledger primitives

## Added
- JSON-serializable ledger snapshots with an explicit format version.
- Task claims with UTC lease timestamps and owner identity.
- Checkpoint updates restricted to the current unexpired claim owner.
- Terminal completion restricted to the current unexpired claim owner.
- Expired-claim recovery that requeues work within the retry budget and fails it after exhaustion.
- Validation that every RUNNING task has exactly one matching claim lease.

## Persistence adapter still required
The ledger module defines a deterministic serialization and lease contract. It does not yet persist to GitHub Issues, an artifact store, or a database. The next integration step must provide a durable compare-and-swap or equivalent claim mechanism so two workflow runs cannot claim the same task concurrently. A plain read-then-write without concurrency protection is not sufficient.

Secrets and tokens remain outside the ledger. Persist only task metadata, path ownership, checkpoints, retry counts, lease timestamps, and evidence links.
