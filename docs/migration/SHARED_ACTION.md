# Version-pinned shared handoff action

The composite action at `.github/actions/validate-handoff` validates that a handoff is scoped to one of the two approved project repositories and that its captured SHA and changed-file manifest still match a fresh snapshot.

After this change is merged, a project workflow can invoke it using an immutable commit SHA:

```yaml
- name: Validate exact agent handoff
  uses: OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/.github/actions/validate-handoff@FULL_COMMIT_SHA
  with:
    repository: ${{ github.repository }}
    pull-request: ${{ steps.pr.outputs.number }}
    head-sha: ${{ steps.pr.outputs.head_sha }}
    current-head-sha: ${{ steps.pr.outputs.current_head_sha }}
    changed-files: ${{ steps.pr.outputs.changed_files_json }}
```

The caller must obtain the PR number, current head SHA and changed-file list from a fresh GitHub API read. Do not pass values copied from an untrusted issue comment or stale workflow event without revalidation.

The action has no token permissions, does not call GitHub, and does not approve or merge. It is a local policy gate only. Project workflows remain responsible for their existing GitHub App identities, permission scopes, checks, and owner-signoff rules.
