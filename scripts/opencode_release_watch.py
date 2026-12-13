"""Open a re-evaluation issue when a newer stable OpenCode release appears."""
from __future__ import annotations

import json
import os
import re
import subprocess

PINNED_RELEASE = "v2.5.1"
UPSTREAM_REPOSITORY = "anomalyco/opencode"
ISSUE_TITLE = "OpenCode {tag} is available for re-evaluation"


def release_version(tag: str) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", tag)
    return tuple(int(part) for part in match.groups()) if match else None


def newer_stable(releases: list[dict], pinned: str) -> dict | None:
    pinned_version = release_version(pinned)
    candidates = [
        release
        for release in releases
        if not release.get("prerelease")
        and not release.get("draft")
        and release_version(release.get("tag_name", "")) is not None
    ]
    newer = [
        release for release in candidates
        if release_version(release["tag_name"]) > pinned_version
    ]
    return max(newer, key=lambda release: release_version(release["tag_name"])) if newer else None


def _body(upstream: str, pinned: str, release: dict) -> str:
    tag = release["tag_name"]
    return f"""This issue was created by an AI agent (OpenHands) on behalf of the user.

Upstream `{upstream}` published stable release `{tag}` on {release['published_at']}: {release['html_url']}

The repository is pinned to `{pinned}`, which does not register a config-declared, credential-free provider in a network-disabled container, so the loopback acceptance gate is blocked. Re-evaluate on the new pin:

1. Verify the release provenance and digest with the existing provenance workflow, updated to `{tag}`.
2. Build the pinned image with `build-opencode-v251-image.yml`, renamed or parameterized for the new pin.
3. Run the loopback mock acceptance and record the result in `docs/OPENCODE_MOCK_ACCEPTANCE.md`.
4. Keep the Python trusted executor as the only enabled patch-execution path unless the gate passes.

Reopen conditions and the earlier evidence are in `docs/OPENCODE_MOCK_ACCEPTANCE.md`."""


def _gh(*args: str) -> str:
    return subprocess.run(
        ["gh", *args], check=True, capture_output=True, text=True, timeout=60,
    ).stdout


def main() -> int:
    upstream = os.environ.get("UPSTREAM_REPOSITORY", UPSTREAM_REPOSITORY)
    pinned = os.environ.get("PINNED_RELEASE", PINNED_RELEASE)
    releases = json.loads(_gh("api", f"repos/{upstream}/releases?per_page=50"))
    newest = newer_stable(releases, pinned)
    if newest is None:
        print(f"No stable release newer than {pinned}")
        return 0
    tag = newest["tag_name"]
    title = ISSUE_TITLE.format(tag=tag)
    existing = json.loads(_gh("issue", "list", "--state", "open", "--limit", "100", "--json", "title"))
    if any(issue["title"] == title for issue in existing):
        print(f"Open issue already tracks {tag}")
        return 0
    _gh("issue", "create", "--title", title, "--body", _body(upstream, pinned, newest))
    print(f"Opened issue for {tag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
