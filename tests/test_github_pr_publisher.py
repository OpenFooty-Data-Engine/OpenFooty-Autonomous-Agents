import hashlib
import unittest
from email.message import Message
from urllib.error import HTTPError
from unittest.mock import patch

from openfooty_agents.execution.sandbox import CheckResult, ExecutionResult
from openfooty_agents.integrations.github_pr_publisher import (
    GitHubPullRequestPublisher, PublishError,
)
from openfooty_agents.providers.routing import FailureKind


BASE = "a" * 40
TREE = "b" * 40
PATCH = "diff --git a/sample.py b/sample.py\n--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n"


class FakePublisher(GitHubPullRequestPublisher):
    def __init__(self, *, tree_sha=TREE, token="test-token"):
        super().__init__(token)
        self.calls = []
        self.tree_sha = tree_sha

    def _request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if method == "GET" and "/git/ref/heads/main" in path:
            return {"object": {"type": "commit", "sha": BASE}}
        if method == "GET" and "/git/commits/" in path:
            return {"tree": {"sha": "c" * 40}}
        if method == "POST" and path.endswith("/git/blobs"):
            return {"sha": "d" * 40}
        if method == "POST" and path.endswith("/git/trees"):
            return {"sha": self.tree_sha}
        if method == "POST" and path.endswith("/git/commits"):
            return {"sha": "e" * 40}
        if method == "POST" and path.endswith("/git/refs"):
            return {"ref": payload["ref"]}
        if method == "POST" and path.endswith("/pulls"):
            return {
                "number": 42,
                "html_url": "https://github.com/OpenFooty-Data-Engine/football-prediction-app/pull/42",
                "state": "open", "draft": False,
                "head": {"ref": "agent/task-42-" + BASE[:8] + "-" + hashlib.sha256(PATCH.encode("utf-8")).hexdigest()[:8], "sha": "e" * 40},
                "base": {"ref": "main", "sha": BASE},
            }
        raise AssertionError((method, path, payload))


def execution(tree_sha=TREE):
    import hashlib
    return ExecutionResult(
        True, ("sample.py",), (CheckResult(("python", "-m", "unittest"), 0, "ok"),),
        "", BASE, hashlib.sha256(PATCH.encode("utf-8")).hexdigest(), tree_sha,
    )


class GitHubPullRequestPublisherTests(unittest.TestCase):
    def test_verifies_authenticated_github_login_exactly(self):
        class IdentityPublisher(FakePublisher):
            def _request(self, method, path, payload=None):
                self.calls.append((method, path, payload))
                if method == "GET" and path == "/user":
                    return {"login": "Cyber-Ghorst"}
                raise AssertionError((method, path))

        publisher = IdentityPublisher()
        self.assertEqual(publisher.verify_identity("Cyber-Ghorst"), "Cyber-Ghorst")
        with self.assertRaises(PublishError):
            publisher.verify_identity("another-account")

    def test_rejects_malformed_expected_publisher_login(self):
        with self.assertRaises(PublishError):
            FakePublisher().verify_identity("not a valid login")

    def test_prefers_primary_publisher_before_rate_limit_failover(self):
        from unittest.mock import patch

        class CredentialPublisher(FakePublisher):
            def _request(self, method, path, payload=None):
                self.calls.append((method, path, payload))
                if method == "GET" and path == "/user":
                    return {"login": "primary-publisher"}
                raise AssertionError((method, path))

        with patch.dict("os.environ", {
            "CYBER_GHORST_PUBLISHER_TOKEN": "cyber-token",
            "OPENFOOTY_EXPECTED_PUBLISHER_LOGIN": "primary-publisher",
            "OPENFOOTY_REQUIRE_PUBLISHER_IDENTITY": "true",
        }, clear=False):
            publisher = CredentialPublisher()
            publisher._select_publisher_credential("task-1")
            self.assertEqual(publisher._token, "test-token")
            self.assertEqual(publisher._alternate_token, "cyber-token")
    def test_rejects_duplicate_publisher_credentials(self):
        from unittest.mock import patch

        with patch.dict("os.environ", {
            "CYBER_GHORST_PUBLISHER_TOKEN": "same-token",
            "OPENFOOTY_EXPECTED_PUBLISHER_LOGIN": "primary-publisher",
            "OPENFOOTY_REQUIRE_PUBLISHER_IDENTITY": "true",
        }, clear=False):
            with self.assertRaises(PublishError):
                FakePublisher(token="same-token")._select_publisher_credential("task-2")

    def test_publishes_only_exact_tested_tree_as_reviewable_pr(self):
        publisher = FakePublisher()
        result = publisher.publish_pull_request(
            repository="OpenFooty-Data-Engine/football-prediction-app",
            task_id="task-42", base_branch="main", base_sha=BASE,
            files={"sample.py": "VALUE = 2\n"}, patch=PATCH,
            execution=execution(), title="Update sample", body="Tests passed.",
        )
        self.assertEqual(result.pull_request_number, 42)
        self.assertEqual(result.tree_sha, TREE)
        pr_call = next(call for call in publisher.calls if call[1].endswith("/pulls"))
        self.assertFalse(pr_call[2]["draft"])
        self.assertNotIn("merge", pr_call[2])

    def test_publisher_retries_same_request_with_identity_verified_backup_after_rate_limit(self):
        class FailoverPublisher(GitHubPullRequestPublisher):
            def __init__(self):
                super().__init__("primary-token")
                self._alternate_token = "secondary-token"
                self._expected_login = "jacksonader003-ship-it"
                self._alternate_expected_login = "Cyber-Ghorst"
                self.calls = []
            def _request_with_token(self, token, method, path, payload=None):
                self.calls.append((token, method, path, payload))
                if token == "primary-token":
                    raise PublishError("rate limited", kind=FailureKind.COOLDOWN, status_code=403)
                if method == "GET" and path == "/user":
                    return {"login": "Cyber-Ghorst"}
                return {"accepted": True}

        publisher = FailoverPublisher()
        result = publisher._request("POST", "/repos/owner/repo/pulls", {"title": "safe"})
        self.assertEqual(result, {"accepted": True})
        self.assertTrue(publisher._fallback_used)
        self.assertEqual(publisher._token, "secondary-token")
        self.assertEqual(publisher.calls, [
            ("primary-token", "POST", "/repos/owner/repo/pulls", {"title": "safe"}),
            ("secondary-token", "GET", "/user", None),
            ("secondary-token", "POST", "/repos/owner/repo/pulls", {"title": "safe"}),
        ])

    def test_publisher_does_not_fail_over_on_permission_error(self):
        class NoFailoverPublisher(GitHubPullRequestPublisher):
            def __init__(self):
                super().__init__("primary-token")
                self._alternate_token = "secondary-token"
                self.calls = []
            def _request_with_token(self, token, method, path, payload=None):
                self.calls.append(token)
                raise PublishError("permission denied", kind=FailureKind.UNKNOWN, status_code=403)

        publisher = NoFailoverPublisher()
        with self.assertRaises(PublishError):
            publisher._request("POST", "/repos/owner/repo/pulls", {})
        self.assertEqual(publisher.calls, ["primary-token"])
        self.assertFalse(publisher._fallback_used)
    def test_github_429_is_a_deferred_cooldown_with_retry_after(self):
        headers = Message()
        headers["Retry-After"] = "75"
        error = HTTPError("https://api.github.com", 429, "rate limited", headers, None)
        with patch("openfooty_agents.integrations.github_pr_publisher.urlopen", side_effect=error):
            with self.assertRaises(PublishError) as caught:
                GitHubPullRequestPublisher("test-token")._request("GET", "/user")
        self.assertEqual(caught.exception.kind, FailureKind.COOLDOWN)
        self.assertEqual(caught.exception.retry_after_seconds, 75)

    def test_reuses_existing_exact_ref_and_pull_request_after_interrupted_publish(self):
        expected_ref = "agent/task-42-" + BASE[:8] + "-" + hashlib.sha256(PATCH.encode("utf-8")).hexdigest()[:8]
        class ExistingPublisher(FakePublisher):
            def _request(self, method, path, payload=None):
                self.calls.append((method, path, payload))
                if method == "GET" and "/git/ref/heads/main" in path:
                    return {"object": {"type": "commit", "sha": BASE}}
                if method == "GET" and "/git/commits/" in path:
                    return {"tree": {"sha": "c" * 40}}
                if method == "POST" and path.endswith("/git/blobs"):
                    return {"sha": "d" * 40}
                if method == "POST" and path.endswith("/git/trees"):
                    return {"sha": TREE}
                if method == "POST" and path.endswith("/git/commits"):
                    return {"sha": "e" * 40}
                if method == "POST" and path.endswith("/git/refs"):
                    raise PublishError("already exists", status_code=422)
                if method == "GET" and "/git/ref/heads/agent/" in path:
                    return {"object": {"sha": "e" * 40}}
                if method == "POST" and path.endswith("/pulls"):
                    raise PublishError("already exists", status_code=422)
                if method == "GET" and "/pulls?head=" in path:
                    return [{
                        "number": 42,
                        "html_url": "https://github.com/OpenFooty-Data-Engine/football-prediction-app/pull/42",
                        "state": "open", "draft": False,
                        "head": {"ref": expected_ref, "sha": "e" * 40},
                        "base": {"ref": "main", "sha": BASE},
                    }]
                raise AssertionError((method, path, payload))
        result = ExistingPublisher().publish_pull_request(
            repository="OpenFooty-Data-Engine/football-prediction-app",
            task_id="task-42", base_branch="main", base_sha=BASE,
            files={"sample.py": "VALUE = 2\n"}, patch=PATCH,
            execution=execution(), title="Update sample", body="Tests passed.",
        )
        self.assertEqual(result.pull_request_number, 42)

    def test_updates_only_the_exact_reviewed_pr_branch_without_creating_another_pr(self):
        head = "f" * 40
        branch_name = "agent/existing-feature"
        class InPlacePublisher(FakePublisher):
            def _request(self, method, path, payload=None):
                self.calls.append((method, path, payload))
                if method == "GET" and path.endswith("/pulls/42"):
                    return {
                        "number": 42,
                        "html_url": "https://github.com/OpenFooty-Data-Engine/football-prediction-app/pull/42",
                        "state": "open", "draft": False,
                        "head": {
                            "ref": branch_name,
                            "sha": "e" * 40 if getattr(self, "updated", False) else head,
                            "repo": {"full_name": "OpenFooty-Data-Engine/football-prediction-app"},
                        },
                        "base": {"ref": "main", "sha": BASE},
                    }
                if method == "GET" and path.endswith(f"/git/commits/{head}"):
                    return {"tree": {"sha": "c" * 40}}
                if method == "POST" and path.endswith("/git/blobs"):
                    return {"sha": "d" * 40}
                if method == "POST" and path.endswith("/git/trees"):
                    return {"sha": TREE}
                if method == "POST" and path.endswith("/git/commits"):
                    self.assert_parent = payload["parents"]
                    return {"sha": "e" * 40}
                if method == "GET" and path.endswith(f"/git/refs/heads/{branch_name}"):
                    return {"object": {"sha": head}}
                if method == "PATCH" and path.endswith(f"/git/refs/heads/{branch_name}"):
                    self.ref_update = payload
                    self.updated = True
                    return {"object": {"sha": "e" * 40}}
                raise AssertionError((method, path, payload))

        patch_text = PATCH
        repair_exec = ExecutionResult(
            True, ("sample.py",),
            (CheckResult(("python", "-m", "unittest"), 0, "ok"),),
            "", head, hashlib.sha256(patch_text.encode("utf-8")).hexdigest(), TREE,
        )
        publisher = InPlacePublisher()
        result = publisher.update_reviewed_pull_request(
            repository="OpenFooty-Data-Engine/football-prediction-app",
            task_id="repair-task-42",
            pull_request=42,
            branch=branch_name,
            expected_head_sha=head,
            tested_base_sha=BASE,
            files={"sample.py": "VALUE = 3\\n"},
            patch=patch_text,
            execution=repair_exec,
        )
        self.assertEqual(result.pull_request_number, 42)
        self.assertEqual(result.branch, branch_name)
        self.assertEqual(result.commit_sha, "e" * 40)
        self.assertEqual(publisher.assert_parent, [head])
        self.assertEqual(publisher.ref_update, {"sha": "e" * 40, "force": False})
        self.assertFalse(any(method == "POST" and path.endswith("/pulls") for method, path, _ in publisher.calls))
        self.assertTrue(any(method == "PATCH" and path.endswith("/git/refs/heads/" + branch_name) for method, path, _ in publisher.calls))

    def test_refuses_in_place_repair_when_reviewed_head_has_moved(self):
        class MovedHead(FakePublisher):
            def _request(self, method, path, payload=None):
                self.calls.append((method, path, payload))
                if method == "GET" and path.endswith("/pulls/42"):
                    return {
                        "number": 42, "state": "open", "draft": False,
                        "head": {"ref": "agent/existing-feature", "sha": "e" * 40, "repo": {"full_name": "OpenFooty-Data-Engine/football-prediction-app"}},
                        "base": {"ref": "main", "sha": BASE},
                    }
                raise AssertionError((method, path, payload))

        head = "f" * 40
        repair_exec = ExecutionResult(
            True, ("sample.py",),
            (CheckResult(("python", "-m", "unittest"), 0, "ok"),),
            "", head, hashlib.sha256(PATCH.encode("utf-8")).hexdigest(), TREE,
        )
        publisher = MovedHead()
        with self.assertRaisesRegex(PublishError, "exact head changed"):
            publisher.update_reviewed_pull_request(
                repository="OpenFooty-Data-Engine/football-prediction-app",
                task_id="repair-task-42", pull_request=42,
                branch="agent/existing-feature", expected_head_sha=head,
                tested_base_sha=BASE, files={"sample.py": "VALUE = 3\\n"},
                patch=PATCH, execution=repair_exec,
            )
        self.assertFalse(any(method == "PATCH" for method, _, _ in publisher.calls))

    def test_refuses_draft_pr_before_any_in_place_branch_update(self):
        head = "f" * 40
        class DraftPR(FakePublisher):
            def _request(self, method, path, payload=None):
                self.calls.append((method, path, payload))
                if method == "GET" and path.endswith("/pulls/42"):
                    return {
                        "number": 42, "state": "open", "draft": True,
                        "head": {
                            "ref": "agent/existing-feature", "sha": head,
                            "repo": {"full_name": "OpenFooty-Data-Engine/football-prediction-app"},
                        },
                        "base": {"ref": "main", "sha": BASE},
                    }
                raise AssertionError((method, path, payload))

        repair_exec = ExecutionResult(
            True, ("sample.py",),
            (CheckResult(("python", "-m", "unittest"), 0, "ok"),),
            "", head, hashlib.sha256(PATCH.encode("utf-8")).hexdigest(), TREE,
        )
        publisher = DraftPR()
        with self.assertRaisesRegex(PublishError, "Reviewed PR identity"):
            publisher.update_reviewed_pull_request(
                repository="OpenFooty-Data-Engine/football-prediction-app",
                task_id="repair-task-42", pull_request=42,
                branch="agent/existing-feature", expected_head_sha=head,
                tested_base_sha=BASE, files={"sample.py": "VALUE = 3\\n"},
                patch=PATCH, execution=repair_exec,
            )
        self.assertFalse(any(method in {"POST", "PATCH"} for method, _, _ in publisher.calls))

    def test_github_403_without_rate_limit_headers_remains_a_non_retryable_error(self):
        headers = Message()
        error = HTTPError("https://api.github.com", 403, "permission denied", headers, None)
        with patch("openfooty_agents.integrations.github_pr_publisher.urlopen", side_effect=error):
            with self.assertRaises(PublishError) as caught:
                GitHubPullRequestPublisher("test-token")._request("GET", "/user")
        self.assertEqual(caught.exception.kind, FailureKind.UNKNOWN)

    def test_rejects_pr_response_with_unexpected_head_sha(self):
        class WrongHead(FakePublisher):
            def _request(self, method, path, payload=None):
                result = super()._request(method, path, payload)
                if method == "POST" and path.endswith("/pulls"):
                    result["head"]["sha"] = "f" * 40
                return result
        with self.assertRaises(PublishError):
            WrongHead().publish_pull_request(
                repository="OpenFooty-Data-Engine/football-prediction-app",
                task_id="task-42", base_branch="main", base_sha=BASE,
                files={"sample.py": "VALUE = 2\\n"}, patch=PATCH,
                execution=execution(), title="Update sample", body="Tests passed.",
            )

    def test_rejects_tree_that_differs_from_tested_tree_before_creating_ref(self):
        publisher = FakePublisher(tree_sha="f" * 40)
        with self.assertRaises(PublishError):
            publisher.publish_pull_request(
                repository="OpenFooty-Data-Engine/football-prediction-app",
                task_id="task-42", base_branch="main", base_sha=BASE,
                files={"sample.py": "VALUE = 2\n"}, patch=PATCH,
                execution=execution(), title="Update sample", body="Tests passed.",
            )
        self.assertFalse(any(call[1].endswith("/git/refs") for call in publisher.calls))
        self.assertFalse(any(call[1].endswith("/pulls") for call in publisher.calls))

    def test_rejects_failed_or_incomplete_execution_evidence(self):
        publisher = FakePublisher()
        failed = ExecutionResult(False, ("sample.py",), (), "test failed")
        with self.assertRaises(ValueError):
            publisher.publish_pull_request(
                repository="OpenFooty-Data-Engine/football-prediction-app",
                task_id="task-42", base_branch="main", base_sha=BASE,
                files={"sample.py": "VALUE = 2\n"}, patch=PATCH,
                execution=failed, title="Update sample", body="",
            )

    def test_rejects_stale_base_and_unsafe_paths(self):
        publisher = FakePublisher()
        with self.assertRaises(ValueError):
            publisher.publish_pull_request(
                repository="external/repo", task_id="task-42", base_branch="main",
                base_sha=BASE, files={"sample.py": "VALUE = 2\n"}, patch=PATCH,
                execution=execution(), title="Update sample", body="",
            )
        with self.assertRaises(ValueError):
            publisher.publish_pull_request(
                repository="OpenFooty-Data-Engine/football-prediction-app",
                task_id="task-42", base_branch="main", base_sha=BASE,
                files={".env": "SECRET"}, patch=PATCH, execution=execution(),
                title="Update sample", body="",
            )

    def test_requires_current_main_sha(self):
        class StaleBase(FakePublisher):
            def _request(self, method, path, payload=None):
                if method == "GET" and "/git/ref/heads/main" in path:
                    return {"object": {"type": "commit", "sha": "f" * 40}}
                return super()._request(method, path, payload)
        with self.assertRaises(PublishError):
            StaleBase().publish_pull_request(
                repository="OpenFooty-Data-Engine/football-prediction-app",
                task_id="task-42", base_branch="main", base_sha=BASE,
                files={"sample.py": "VALUE = 2\n"}, patch=PATCH,
                execution=execution(), title="Update sample", body="",
            )


if __name__ == "__main__":
    unittest.main()


class ClosedPullRequestRepairTests(unittest.TestCase):
    """A closed pull request can never accept a repair; say so precisely."""

    def publisher(self, state, reported_head=None):
        head = "f" * 40
        branch_name = "agent/existing-feature"

        class ClosedPublisher(FakePublisher):
            def _request(self, method, path, payload=None):
                self.calls.append((method, path, payload))
                if method == "GET" and path.endswith("/pulls/42"):
                    return {
                        "number": 42, "state": state, "draft": False,
                        "head": {"ref": branch_name, "sha": reported_head or head,
                                 "repo": {"full_name": "OpenFooty-Data-Engine/football-prediction-app"}},
                        "base": {"ref": "main", "sha": BASE},
                    }
                raise AssertionError((method, path, payload))

        return ClosedPublisher(), head, branch_name

    def repair(self, publisher, head, branch_name):
        repair_exec = ExecutionResult(
            True, ("sample.py",),
            (CheckResult(("python", "-m", "unittest"), 0, "ok"),),
            "", head, hashlib.sha256(PATCH.encode("utf-8")).hexdigest(), TREE,
        )
        return publisher.update_reviewed_pull_request(
            repository="OpenFooty-Data-Engine/football-prediction-app",
            task_id="repair-task-42",
            pull_request=42,
            branch=branch_name,
            expected_head_sha=head,
            tested_base_sha=BASE,
            files={"sample.py": "VALUE = 3\n"},
            patch=PATCH,
            execution=repair_exec,
        )

    def test_closed_pull_request_is_reported_as_closed(self):
        publisher, head, branch = self.publisher("closed")
        with self.assertRaises(PublishError) as raised:
            self.repair(publisher, head, branch)
        self.assertEqual(
            str(raised.exception),
            "Reviewed pull request is closed; a repair cannot be published",
        )
        # The ledger retries a bounded invalid-output failure to a terminal
        # state instead of blocking forever on a condition that cannot change.
        self.assertIs(raised.exception.kind, FailureKind.INVALID_OUTPUT)

    def test_moved_head_is_still_reported_as_a_moved_head(self):
        publisher, head, branch = self.publisher("open", reported_head="a" * 40)
        with self.assertRaises(PublishError) as raised:
            self.repair(publisher, head, branch)
        self.assertEqual(
            str(raised.exception),
            "Reviewed PR identity or exact head changed; refusing in-place repair",
        )
