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


class ExecutorLayerCacheTests(unittest.TestCase):
    """Executor image layers are cached locally, never through the gha exporter."""

    def setUp(self):
        self.text = (WORKFLOWS / "coordinator-cycle.yml").read_text()

    def test_the_build_reads_and_writes_a_local_layer_cache(self):
        self.assertIn("cache-from: type=local,src=state/executor-build-cache-${{ matrix.worker_id }}", self.text)
        self.assertIn("cache-to: type=local,dest=state/executor-build-cache-${{ matrix.worker_id }},mode=max", self.text)

    def test_the_layer_cache_is_carried_by_actions_cache(self):
        self.assertIn("uses: actions/cache/restore@", self.text)
        self.assertIn("uses: actions/cache/save@", self.text)
        path = "path: state/executor-build-cache-${{ matrix.worker_id }}"
        self.assertEqual(self.text.count(path), 2, "the same directory must be restored and saved")

    def test_the_layer_cache_is_only_saved_when_it_was_missing(self):
        self.assertIn("steps.executor-cache.outputs.cache-hit != 'true'", self.text)

    def test_the_layer_cache_key_tracks_the_dockerfile(self):
        self.assertIn(
            "key: executor-build-cache-${{ matrix.worker_id }}-${{ hashFiles('.github/isolated-worker.Dockerfile') }}",
            self.text,
        )
