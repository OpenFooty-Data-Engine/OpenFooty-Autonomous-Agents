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
