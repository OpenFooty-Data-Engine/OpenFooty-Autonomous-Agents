"""Offline integration acceptance test for the agent runtime building blocks.

This exercises real reconnaissance, task dispatch/ledger settlement, strict
patch parsing, guarded patch execution, publisher validation, and the exact-SHA
completion gate. GitHub/provider boundaries are faked; no credentials or network
calls are used. It is not a production OS-sandbox or live-provider E2E test.
"""
from __future__ import annotations

from datetime import datetime, timezone
import subprocess
import tempfile
from pathlib import Path
import unittest

from openfooty_agents.coordinator.completion import (
    CheckEvidence, CompletionEvidence, IndependentReview,
)
from openfooty_agents.coordinator.ledger import (
    LedgerSnapshot, decode_snapshot, encode_snapshot,
)
from openfooty_agents.coordinator.scheduler import (
    Task, WorkItem, attach_reconnaissance,
)
from openfooty_agents.coordinator.worker import ExecutionOutcome, dispatch_once
from openfooty_agents.execution.sandbox import execute_patch_in_checkout
from openfooty_agents.integrations.github_pr_publisher import (
    GitHubPullRequestPublisher,
)
from openfooty_agents.providers.code_patch import parse_patch_proposal
from openfooty_agents.recon.scanner import scan_repository


REPOSITORY = "OpenFooty-Data-Engine/football-prediction-app"
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
PATCH = """diff --git a/sample.py b/sample.py
--- a/sample.py
+++ b/sample.py
@@ -1 +1 @@
-VALUE = 1
+VALUE = 2
"""


class MemoryStore:
    """CAS-shaped test ledger; persists through the real JSON codec."""

    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.blob_sha = "version-1"

    def load(self):
        return type("Version", (), {
            "snapshot": self.snapshot, "blob_sha": self.blob_sha,
        })()

    def save(self, snapshot, expected_blob_sha):
        if expected_blob_sha != self.blob_sha:
            raise RuntimeError("CAS conflict")
        self.snapshot = decode_snapshot(encode_snapshot(snapshot))
        self.blob_sha = f"version-{int(self.blob_sha.split('-')[-1]) + 1}"
        return self.load()


class FakeGitHubPublisher(GitHubPullRequestPublisher):
    """Exercise publisher validation and call ordering without GitHub access."""

    def __init__(self, execution):
        super().__init__("offline-test-token")
        self.execution = execution
        self.calls = []
        self.base_sha = execution.base_sha
        self.commit_sha = "d" * 40

    def _request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if method == "GET" and "/git/ref/heads/main" in path:
            return {"object": {"type": "commit", "sha": self.base_sha}}
        if method == "GET" and "/git/commits/" in path:
            return {"tree": {"sha": "c" * 40}}
        if method == "POST" and path.endswith("/git/blobs"):
            return {"sha": "a" * 40}
        if method == "POST" and path.endswith("/git/trees"):
            return {"sha": self.execution.result_tree_sha}
        if method == "POST" and path.endswith("/git/commits"):
            return {"sha": self.commit_sha}
        if method == "POST" and path.endswith("/git/refs"):
            return {"ref": payload["ref"]}
        if method == "POST" and path.endswith("/pulls"):
            return {
                "number": 7,
                "html_url": f"https://github.com/{REPOSITORY}/pull/7",
                "state": "open",
                "draft": False,
                "head": {"ref": payload["head"], "sha": self.commit_sha},
                "base": {"ref": "main", "sha": self.base_sha},
            }
        raise AssertionError((method, path, payload))


class OfflineRuntimeAcceptanceTests(unittest.TestCase):
    def test_recon_dispatch_patch_test_publish_and_exact_head_settlement(self):
        with tempfile.TemporaryDirectory(prefix="openfooty-runtime-e2e-") as directory:
            checkout = Path(directory)
            (checkout / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
            (checkout / "test_sample.py").write_text(
                "import unittest\nimport sample\n"
                "class SampleTest(unittest.TestCase):\n"
                "    def test_value_updated(self):\n"
                "        self.assertEqual(sample.VALUE, 2)\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            subprocess.run(["git", "-C", str(checkout), "config", "user.name", "Offline Test"], check=True)
            subprocess.run(["git", "-C", str(checkout), "config", "user.email", "offline@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(checkout), "add", "sample.py", "test_sample.py"], check=True)
            subprocess.run(["git", "-C", str(checkout), "commit", "-qm", "fixture base"], check=True)
            base_sha = subprocess.check_output(
                ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True,
            ).strip()

            # Mandatory pre-task reconnaissance is performed on the exact base.
            reconnaissance = scan_repository(checkout)
            self.assertEqual(reconnaissance["git"]["head_sha"], base_sha)
            task = Task(
                task_id="offline-e2e-001",
                repository=REPOSITORY,
                title="Change the sample constant",
                priority=1,
                work_items=(WorkItem(
                    "change-value", "Update sample.py", ("sample.py",),
                    ("The sample unit test passes",),
                ),),
                acceptance_criteria=("A reviewable PR is backed by exact tested-tree evidence",),
            )
            task = attach_reconnaissance(task, reconnaissance["scan_id"], reconnaissance["git"]["head_sha"])
            store = MemoryStore(LedgerSnapshot((task,)))
            proposal = parse_patch_proposal(
                __import__("json").dumps({
                    "summary": "Update sample constant",
                    "patch": PATCH,
                    "tests": ["sample test passes"],
                }),
                ("sample.py",),
            )

            def offline_executor(claimed_task):
                self.assertEqual(claimed_task.reconnaissance_sha, reconnaissance["scan_id"])
                execution = execute_patch_in_checkout(
                    proposal,
                    checkout=checkout,
                    expected_base_sha=base_sha,
                    allowed_paths=("sample.py",),
                    trusted_test_commands=(("python", "-B", "-m", "unittest", "discover", "-s", ".", "-p", "test_sample.py", "-v"),),
                    command_timeout_seconds=30,
                )
                self.assertTrue(execution.success, execution.failure)
                self.assertEqual(execution.base_sha, base_sha)
                self.assertEqual(execution.changed_paths, ("sample.py",))

                publisher = FakeGitHubPublisher(execution)
                published = publisher.publish_pull_request(
                    repository=REPOSITORY,
                    task_id=claimed_task.task_id,
                    base_branch="main",
                    base_sha=base_sha,
                    files={"sample.py": (checkout / "sample.py").read_text(encoding="utf-8")},
                    patch=PATCH,
                    execution=execution,
                    title="Offline runtime acceptance",
                    body="Created by a mocked publisher in an offline integration test.",
                )
                self.assertEqual(published.tree_sha, execution.result_tree_sha)
                self.assertTrue(any(call[1].endswith("/pulls") for call in publisher.calls))
                self.assertFalse(any(call[0] == "PATCH" for call in publisher.calls))

                head = published.commit_sha
                evidence = CompletionEvidence(
                    repository=REPOSITORY,
                    pull_request=published.pull_request_number,
                    pr_state="open",
                    is_draft=False,
                    merged=False,
                    author_id="engineering-test",
                    pr_head_sha=head,
                    tested_base_sha=execution.base_sha,
                    tested_tree_sha=execution.result_tree_sha,
                    published_tree_sha=published.tree_sha,
                    required_checks=("unit-tests", "handoff-action-smoke"),
                    check_runs=(
                        CheckEvidence("unit-tests", head, "completed", "success"),
                        CheckEvidence("handoff-action-smoke", head, "completed", "success"),
                    ),
                    independent_review=IndependentReview(
                        "independent-auditor-test", "auditor", head, "approved",
                    ),
                )
                return ExecutionOutcome(True, completion=evidence)

            result = dispatch_once(
                store, offline_executor, owner="offline-coordinator",
                now=NOW, clock=lambda: NOW, lease_seconds=60,
                heartbeat_interval_seconds=10,
            )
            self.assertEqual(result.status, "completed", result.detail)
            self.assertEqual(store.snapshot.tasks[0].status.value, "completed")
            self.assertFalse(store.snapshot.claims)


if __name__ == "__main__":
    unittest.main()
