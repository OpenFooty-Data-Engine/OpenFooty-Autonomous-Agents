Bounded code-patch proposal contract

The provider adapter can request a structured code proposal, but a model response is untrusted input. The parser accepts only one JSON object with exactly three fields: summary, patch, and tests.

Every changed file must be named in the task path allowlist. Traversal, secret/config names, hidden paths, binary changes, symlinks, renames, deletions, oversized patches, and duplicate file headers are rejected. Test entries are descriptive only and are never executed from model output.

This is a validation boundary, not a code executor. It does not apply a patch, execute tests, push a branch, open a pull request, or settle a ledger task. Those actions require a separately sandboxed GitHub runner with a fixed command allowlist and a verified PR/check result. The dispatcher must not treat generated prose or a syntactically valid diff as task completion.
