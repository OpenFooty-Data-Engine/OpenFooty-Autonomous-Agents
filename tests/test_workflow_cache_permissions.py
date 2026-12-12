import re
import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _workflows() -> list[tuple[str, str]]:
    return [
        (path.name, path.read_text())
        for path in sorted(WORKFLOWS.glob("*.yml"))
    ]


class WorkflowCachePermissionTests(unittest.TestCase):
    def test_github_actions_cache_exports_require_actions_write(self):
        # The GHA cache API rejects exports from a token without `actions: write`
        # ("cache write denied: token has no writable scopes"), which fails the
        # whole build step before any task runs.
        offenders = []
        for name, text in _workflows():
            if "cache-to: type=gha" not in text:
                continue
            permissions = set(re.findall(r"^\s{4,6}([a-z-]+):\s*write\s*$", text, re.MULTILINE))
            if "actions" not in permissions:
                offenders.append(name)
        self.assertEqual(offenders, [])

    def test_executor_builds_do_not_export_the_actions_cache(self):
        offenders = [
            name for name, text in _workflows()
            if "cache-to: type=gha" in text
        ]
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
