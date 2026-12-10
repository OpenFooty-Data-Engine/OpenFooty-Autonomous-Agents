# Publisher rate-limit resilience

## Publisher identities

The system has two distinct publisher credentials:

- Primary: \`TARGET_REPOSITORY_PUBLISHER_TOKEN\`, expected GitHub login \`jacksonader003-ship-it\`.
- Secondary: \`CYBER_GHORST_PUBLISHER_TOKEN\`, expected GitHub login \`Cyber-Ghorst\`.

They are separate identities and must remain separate from the ledger credential, auditor credential, and dedicated merge credential.

## Failover policy

- The primary remains the default publisher.
- A secondary credential is activated only after an explicit GitHub rate-limit response: HTTP 429, an API rate-limit response, a zero remaining quota header, or a Retry-After response.
- Before use, the secondary token is independently checked against \`/user\` and must authenticate as \`Cyber-Ghorst\`.
- The primary token is expected to authenticate as \`jacksonader003-ship-it\`.
- A single reconciliation run can switch to the secondary at most once. The identical read or write request is retried once; the request is never silently changed.
- Permission failures, missing scopes, SSO restrictions, IP allowlist errors, wrong identities, transport failures, malformed responses, and arbitrary HTTP 403 responses do not trigger failover.
- If the secondary is also rate limited or cannot be verified, the operation stops safely. The next scheduled reconciliation can resume from durable PR and ledger evidence.
- The publisher identity active in the run is added to the publisher exclusion set, along with both known publisher accounts, so neither can satisfy the independent auditor quorum.

## Publishing and reconciliation

The PR publisher retains stable per-task account selection to spread ordinary publication requests across the two accounts. If its selected account reaches a rate limit during publication, it verifies the alternate account and retries the same request once.

The merge-reconciliation workflow now checks the primary publisher first and checks the secondary only when the primary failure is explicitly classified as a rate limit. The Python coordinator repeats identity verification before making API requests; the workflow preflight is not treated as proof of authorization.

The dedicated merge credential remains separate and is never used as a publisher fallback. The GitHub Actions ledger credential and independent auditor credential are also not rotated or substituted by this mechanism.

## Quota and request discipline

- Preserve GitHub response metadata needed to diagnose limits: request ID, remaining quota, reset epoch, and Retry-After.
- Avoid retry loops and do not repeatedly probe an exhausted credential within one reconciliation.
- Paginated reads remain bounded by the operation's existing requirements; no evidence checks, exact-head checks, review quorum, or merge preconditions are skipped to save requests.
- A rate-limit interruption is recorded as a blocked/deferred reconciliation, not as a review rejection or merge failure.
- No account/token rotation is used to evade platform limits; failover is limited to the two owner-authorized publisher identities.

## Safety boundaries

This change does not grant new repository permissions, create tokens, expose secrets, change branch protection, approve reviews, merge PRs, enable production dispatch, or alter the independent reviewer quorum. A publisher account can publish a PR but cannot act as its own independent reviewer.
