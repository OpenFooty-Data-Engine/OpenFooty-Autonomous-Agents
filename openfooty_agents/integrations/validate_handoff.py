"""CLI entry point used by the version-pinned validate-handoff action."""
from __future__ import annotations
import json, os, sys
from openfooty_agents.contracts.role_contract import HandoffManifest

def main() -> int:
    repository = os.environ.get("INPUT_REPOSITORY", "")
    raw_pr = os.environ.get("INPUT_PULL_REQUEST", "")
    head_sha = os.environ.get("INPUT_HEAD_SHA", "")
    current_sha = os.environ.get("INPUT_CURRENT_HEAD_SHA", "")
    raw_files = os.environ.get("INPUT_CHANGED_FILES", "")
    try:
        number = int(raw_pr)
        files = json.loads(raw_files)
        if not isinstance(files, list) or not all(isinstance(path, str) for path in files):
            raise ValueError("changed_files must be a JSON array of strings")
        manifest = HandoffManifest.create(repository, number, head_sha, files)
        if not manifest.matches_snapshot(current_sha, files):
            raise ValueError("current PR snapshot does not match the handoff SHA/file manifest")
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        print(f"Agent handoff validation failed closed: {exc}", file=sys.stderr)
        return 1
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"validated=true\nhead_sha={head_sha}\n")
    print(f"Validated handoff for {repository} PR #{number} at {head_sha}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
