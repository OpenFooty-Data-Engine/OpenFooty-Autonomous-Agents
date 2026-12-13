from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scripts.opencode_release_watch import _gh, newer_stable, release_version


class OpenCodeReleaseWatchTests(unittest.TestCase):
    def test_release_version_accepts_stable_semver(self):
        self.assertEqual(release_version("v2.5.1"), (2, 5, 1))

    def test_release_version_rejects_component_tags(self):
        self.assertIsNone(release_version("cli-rs-v0.1.0-preview.6"))
        self.assertIsNone(release_version("process-daemon-v0.6.1"))

    def test_newer_stable_ignores_prereleases_drafts_and_older_tags(self):
        releases = [
            {"tag_name": "v2.5.1", "prerelease": False, "draft": False},
            {"tag_name": "v2.6.0", "prerelease": True, "draft": False},
            {"tag_name": "v2.7.0", "prerelease": False, "draft": True},
            {"tag_name": "v2.5.0", "prerelease": False, "draft": False},
        ]
        self.assertIsNone(newer_stable(releases, "v2.5.1"))

    def test_newer_stable_picks_highest_stable_release(self):
        releases = [
            {"tag_name": "v2.5.1", "prerelease": False, "draft": False},
            {"tag_name": "v2.6.0", "prerelease": False, "draft": False},
            {"tag_name": "v2.6.2", "prerelease": False, "draft": False},
        ]
        newest = newer_stable(releases, "v2.5.1")
        self.assertEqual(newest["tag_name"], "v2.6.2")

    def test_gh_calls_are_time_bounded(self):
        with patch("scripts.opencode_release_watch.subprocess.run") as run:
            run.return_value = SimpleNamespace(stdout="[]")
            self.assertEqual(_gh("api", "repos/owner/repo/releases"), "[]")
        self.assertEqual(run.call_args.kwargs["timeout"], 60)


if __name__ == "__main__":
    unittest.main()
