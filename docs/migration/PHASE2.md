# Phase 2 — shared runtime extraction

## Components now centralised

- `openfooty_agents/contracts/role_contract.py`: shared role capability policy and immutable PR handoff manifest. The original engine implementation is the source of the initial extraction.
- `openfooty_agents/recovery/structured_output.py`: one bounded corrective-format retry for invalid structured output. Refusal/safety outcomes are terminal; the original payload is not mutated.
- Unit tests cover role separation, exact-SHA and changed-file binding, invalid manifests, retry bounds, refusal handling and input immutability.

## Integration boundary

The original project scripts are not yet redirected to these modules. Their import paths and embedded repository configuration differ, and some review scripts perform privileged GitHub operations. The central package must not silently replace those behaviours.

The next integration step is a version-pinned shared action/runtime interface. Each source repository will retain its own thin adapter for:
- repository identity and allowed target paths;
- GitHub App identity and least-privilege token acquisition;
- project-specific check names and required checks;
- football-domain readiness and lineup QA;
- explicit owner-signoff boundaries.

## Current validation

The CI workflow runs `python -m unittest discover -s tests -v` on every pull request update. A green run on an earlier commit does not validate later commits; the latest PR head must have its own green check before this phase can be accepted.
