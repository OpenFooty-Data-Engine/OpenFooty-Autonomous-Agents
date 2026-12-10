# Engineering 1 and Engineering 2 lanes

The coordinator separates new development from reviewer-feedback repair.

- **Engineering 1** retains the `engineering` role and receives only non-repair tasks from the general queue.
- **Engineering 2** uses `engineering2` and receives only durable repair tasks generated from trusted, actionable, exact-head independent-review findings.
- Repair tasks preserve the original task relationship, finding identifiers, reviewer identity, reviewed SHA, path allowlist, and original acceptance criteria.
- Engineering 2 may propose patches and publish updates through existing isolated execution and publisher controls. It cannot approve reviews, alter branch protection, or merge.
- Both seats use the approved free-provider routing and zero-paid-spend policy.
- The existing repair workflow remains gated by owner-controlled enablement flags. This change defines routing; it does not enable production dispatch.

## Scheduling and safety

Normal cycles explicitly exclude tasks with `repair_of`; repair-only cycles include only tasks with `repair_of`. This prevents Engineering 1 from consuming reviewer repairs and Engineering 2 from taking new development work. Existing ledger CAS, leases, path locks, exact-commit reconnaissance, bounded retries, trusted review, and guarded merge requirements remain in force.

Untrusted reviewers, stale SHAs, invalid paths, missing actionable inline findings, excessive feedback, and exhausted repair limits remain pending or blocked for coordinator/operator handling.
