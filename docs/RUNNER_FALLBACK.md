# Private control-plane runner fallback

The private `OpenFooty-Autonomous-Agents` repository uses a configurable runner selector in every workflow job.

## Primary and fallback

- Primary: `blacksmith-2vcpu-ubuntu-2604` (2-vCPU Linux runner).
- Fallback: GitHub-hosted `ubuntu-latest`.
- Repository variable: `OPENFOOTY_CI_RUNNER`.
- If the variable is unset, workflows default to the Blacksmith 2604 runner.
- To fail over to GitHub-hosted runners, set `OPENFOOTY_CI_RUNNER=ubuntu-latest` in repository Variables. This is an explicit operator switch; it does not silently retry a failed job on a second runner.

The 2604 Blacksmith label was previously proven in the coordinated football project. The central private repository must still validate its own workflow checks on this runner before the change is merged.

## Quota and cost guardrails

- Blacksmith advertises 3,000 free minutes per month. Check the OpenFooty organisation's Usage & Billing dashboard before enabling this route and monitor the remaining allowance.
- Do not enable paid overages, paid add-ons, sticky disks, Docker layer-cache storage or upgrades.
- If the free allowance is exhausted and GitHub-hosted usage is still blocked, pause private control-plane runs rather than incur charges.
- Public football project repositories can continue using standard GitHub-hosted runners, which GitHub lists as free for public repositories.
- Personal GitHub account allowances are not pooled into organisation-owned repositories; runner charges attach to the repository owner.

## Preserved safety

- `OPENFOOTY_PRODUCTION_DISPATCH_ENABLED` and `OPENFOOTY_PRODUCTION_DISPATCH_OWNER_APPROVED` are unchanged.
- The coordinator remains disabled unless both owner-controlled gates are exactly `true`.
- Runner selection does not change provider/model allowlists, secrets, permissions, branch protection, task policy, approval requirements or merge authority.
- A runner failure is not evidence that tests passed. Required checks must complete successfully on the exact commit.

## Operational switch

Use the repository Variables page and set `OPENFOOTY_CI_RUNNER` to exactly one of:

- `blacksmith-2vcpu-ubuntu-2604`
- `ubuntu-latest`

Do not put this non-secret value in Actions Secrets. The switch changes where jobs execute; it does not transfer GitHub minutes between personal accounts.
