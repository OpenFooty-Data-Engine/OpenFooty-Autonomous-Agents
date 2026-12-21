# GitHub completion evidence monitor

`GitHubCompletionEvidenceReader` is the read-only data source for the completion
gate. It fetches the current PR, exact head commit and tree, required check runs,
and review submissions directly from GitHub. It does not trust an agent-provided
summary of checks or approvals.

## Inputs supplied by trusted policy

- approved project repository and PR number;
- tested base SHA and tested tree SHA from the isolated execution/publisher
  attestation;
- required check names from repository policy;
- trusted GitHub logins assigned to the independent auditor role;
- optional owner login allowlist for paths requiring owner sign-off.

## Evidence checks

- PR must still exist and expose a valid current head SHA.
- Published commit must have the exact tested base as its sole parent.
- Published Git tree must equal the tested tree.
- Every required check must be present and successful on the exact PR head.
- Reviews count only when submitted against the exact current head.
- The latest review from an allowed auditor login must be APPROVED and the
  reviewer must differ from the PR author.
- Owner sign-off, when required, must come from an allowlisted owner login on
  that same head.

The reader fails closed on malformed or incomplete/paginated check evidence.
It uses a read-only token and never approves, comments, updates, or merges PRs.

## Snapshot compatibility contract

The completion queue reads canonical CSVs from a snapshot produced by
`OpenFooty-Data-Engine`, not by this repository. The engine validates a dataset
header by exact equality with its own `openfooty.schemas.SCHEMAS`, so a snapshot
produced before a schema change is unreadable and the failure appears as a bare
`ValueError` deep inside the reader.

The contract has three parts:

- **Producer.** A snapshot is produced by `collect-football-data.yml` at a
  specific engine commit. That commit, not the snapshot's timestamp, decides
  which schema the snapshot carries.
- **Consumer.** This repository installs an engine at a specific commit and
  validates against that engine's `SCHEMAS`.
- **Selection.** `completion-investigation.yml` prefers the newest successful
  artifact whose producing commit equals the engine commit it installs, and
  reports the fallback when no such artifact exists.

`scripts/check_snapshot_compatibility.py` runs before the queue is built and
asks the installed engine whether it can read each dataset:

- a header that differs but that the engine widens is a `::warning::`, because
  the reader will widen it in place and the run continues;
- a header the engine refuses is an `::error::` quoting the engine's own
  refusal, naming the artifact, the producing commit and the consuming commit.

The check copies each file before asking the engine, so a verification never
rewrites the snapshot it inspects.

When the engine gains a schema column, the producer must run at or after the
commit that added it before the consumer can use a fresh snapshot. Repairing
this by editing the snapshot by hand is not supported: the engine recomputes
`record_hash` on the widened rows, and a hand-edited file would carry hashes the
producer never emitted.
