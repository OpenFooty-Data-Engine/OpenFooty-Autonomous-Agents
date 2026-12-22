import base64
import unittest
import json
import tempfile
from pathlib import Path
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from openfooty_agents.coordinator.github_merge_runtime import (
    GitHubAPI, PublisherGitHubAPI, execute_gate, load_policy, request_auditor_review, _safe_merge_failure,
    _review_threads, _queued_check_timeouts,
)
from openfooty_agents.coordinator.merge_gate import (
    MergeCheck, MergeEvidence, MergePolicy, MergeReview, MergeThread,
)

HEAD, BASE, TREE = "d" * 40, "b" * 40, "c" * 40


def _stamp(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")


def _check(name, status, *, conclusion="", completed="", started=""):
    return MergeCheck(name, HEAD, status, conclusion, completed, started)


class QueuedCheckTimeoutTests(unittest.TestCase):
    """A check that never leaves the queue must not hold a pull request forever."""

    def test_a_long_queued_optional_check_is_named(self):
        policy = make_policy(max_queued_check_wait_minutes=45)
        checks = (
            _check("unit-tests", "completed", conclusion="success", completed=_stamp(30)),
            _check("third-party-review", "queued", started=_stamp(90)),
        )
        self.assertEqual(_queued_check_timeouts(checks, policy), ("third-party-review",))

    def test_recent_running_required_and_failed_checks_are_never_tolerated(self):
        policy = make_policy(max_queued_check_wait_minutes=45)
        checks = (
            _check("unit-tests", "queued", started=_stamp(120)),
            _check("third-party-review", "queued", started=_stamp(10)),
            _check("running-review", "in_progress", started=_stamp(120)),
            _check("reported-review", "queued", conclusion="failure", started=_stamp(120)),
        )
        self.assertEqual(_queued_check_timeouts(checks, policy), ())

    def test_a_queued_check_without_a_start_timestamp_is_treated_as_never_started(self):
        policy = make_policy(max_queued_check_wait_minutes=45)
        checks=(_check("third-party-review", "queued"),)
        self.assertEqual(_queued_check_timeouts(checks, policy), ("third-party-review",))

    def test_the_wait_can_be_disabled(self):
        policy = make_policy(max_queued_check_wait_minutes=0)
        checks=(_check("third-party-review", "queued", started=_stamp(600)),)
        self.assertEqual(_queued_check_timeouts(checks, policy), ())


def make_policy(**changes):
    value = MergePolicy(
        version="runtime-test-v1", enabled=False, dry_run=True,
        allowed_repositories=("owner/repo",), allowed_base_branches=("main",),
        required_checks=("unit-tests",), auditor_logins=("auditor",),
        owner_logins=("owner",), merge_method="squash",
    )
    return replace(value, **changes)


def make_evidence():
    return MergeEvidence(
        repository="owner/repo", pull_request=5, state="open", is_draft=False,
        merged=False, base_branch="main", author_login="author",
        task_executor_login="executor", head_sha=HEAD, base_sha=BASE,
        tested_base_sha=BASE, tested_tree_sha=TREE, published_tree_sha=TREE,
        checkpoint_repository="owner/repo", checkpoint_pull_request=5,
        checkpoint_base_sha=BASE, checkpoint_tree_sha=TREE,
        checkpoint_required_checks=("unit-tests",),
        checkpoint_auditor_logins=("auditor",),
        checkpoint_owner_signoff_required=False, checkpoint_owner_logins=(),
        changed_paths=("src/app.py",),
        checks=(MergeCheck("unit-tests", HEAD, "completed", "success"),),
        reviews=(MergeReview("auditor", "APPROVED", HEAD, "2026-12-09T10:00:00Z"),),
        threads=(MergeThread("thread", True),),
        live_base_sha=BASE,
    )


UNPINNED_WORKFLOW_B64 = base64.b64encode(b"""on:
  pull_request:
jobs:
  build:
    steps:
      - uses: actions/checkout@v7
""").decode()


class GitHubMergeRuntimeSafetyTests(unittest.TestCase):
    def test_non_allowlisted_repository_is_rejected_before_api_use(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            raw = json.loads(Path("config/merge_policy.example.json").read_text())
            path.write_text(json.dumps(raw))
            with self.assertRaisesRegex(ValueError, "not allowlisted"):
                load_policy(str(path), "attacker/repo")

    def test_missing_token_is_rejected(self):
        with self.assertRaises(ValueError):
            GitHubAPI("")

    def test_pages_rejects_a_self_referential_next_link(self):
        class Response:
            headers = {"Link": '<https://api.github.com/x?page=1>; rel="next"'}
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return b"[]"

        api = GitHubAPI("token", opener=lambda request, timeout=30: Response())
        with self.assertRaisesRegex(RuntimeError, "github_api_pagination_loop"):
            api.pages("/x")

    def test_review_threads_rejects_a_repeated_cursor(self):
        class LoopReader:
            calls = 0
            def graphql(self, query, variables):
                self.calls += 1
                return {"repository": {"pullRequest": {"reviewThreads": {
                    "nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "same"},
                }}}}

        reader = LoopReader()
        with self.assertRaisesRegex(RuntimeError, "github_graphql_pagination_loop"):
            _review_threads(reader, "query", {})
        self.assertEqual(reader.calls, 2)

    def test_review_threads_reads_all_pages(self):
        class TwoPageReader:
            def graphql(self, query, variables):
                if variables["cursor"] is None:
                    return {"repository": {"pullRequest": {"reviewThreads": {
                        "nodes": [{"id": "a", "isResolved": False}],
                        "pageInfo": {"hasNextPage": True, "endCursor": "next"},
                    }}}}
                return {"repository": {"pullRequest": {"reviewThreads": {
                    "nodes": [{"id": "b", "isResolved": True}],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }}}}

        threads = _review_threads(TwoPageReader(), "query", {})
        self.assertEqual(
            [(thread.thread_id, thread.is_resolved) for thread in threads],
            [("a", False), ("b", True)],
        )

    def test_review_threads_stops_at_the_page_limit(self):
        class EndlessReader:
            calls = 0
            def graphql(self, query, variables):
                self.calls += 1
                return {"repository": {"pullRequest": {"reviewThreads": {
                    "nodes": [],
                    "pageInfo": {"hasNextPage": True, "endCursor": f"page-{self.calls}"},
                }}}}

        with patch(
            "openfooty_agents.coordinator.github_merge_runtime.MAX_PAGINATION_PAGES", 2,
        ):
            with self.assertRaisesRegex(RuntimeError, "github_graphql_pagination_limit"):
                _review_threads(EndlessReader(), "query", {})

    def test_http_403_diagnostic_classifies_missing_token_permissions(self):
        import urllib.error
        from email.message import Message

        headers = Message()
        headers["X-Accepted-GitHub-Permissions"] = "pull_requests=write"
        headers["X-GitHub-Request-Id"] = "F123:ABCD:9876"
        error = urllib.error.HTTPError(
            "https://api.github.com/repos/owner/repo/pulls/5/reviews",
            403, "Forbidden", headers,
            __import__("io").BytesIO(b'{"message":"Resource not accessible by personal access token"}'),
        )
        api = GitHubAPI("token", opener=lambda *args, **kwargs: (_ for _ in ()).throw(error))
        with self.assertRaisesRegex(
            RuntimeError,
            r"github_api_http_403_resource_not_accessible;accepted_permissions=pull_requests=write;github_request_id=F123:ABCD:9876",
        ):
            api.request("POST", "https://api.github.com/repos/owner/repo/pulls/5/reviews", {"event": "APPROVE"})

    def test_publisher_api_fails_over_only_after_rate_limit_and_verifies_secondary_identity(self):
        import urllib.error
        from email.message import Message
        from io import BytesIO

        class Response:
            headers = {}
            def __init__(self, payload): self.payload = payload
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return json.dumps(self.payload).encode()

        calls = []
        def opener(request, timeout=30):
            auth = request.get_header("Authorization")
            calls.append(auth)
            if auth == "Bearer primary-token":
                headers = Message()
                headers["X-RateLimit-Remaining"] = "0"
                raise urllib.error.HTTPError("https://api.github.com/user", 403, "Forbidden", headers, BytesIO(b'{"message":"API rate limit exceeded"}'))
            return Response({"login": "Cyber-Ghorst"})

        api = PublisherGitHubAPI("primary-token", "secondary-token", opener=opener)
        self.assertEqual(api.verify_identity(), "Cyber-Ghorst")
        self.assertTrue(api.fallback_used)
        self.assertEqual(api.active_login, "Cyber-Ghorst")
        self.assertEqual(calls, ["Bearer primary-token", "Bearer secondary-token", "Bearer secondary-token"])

    def test_publisher_api_never_fails_over_for_permission_errors(self):
        import urllib.error
        from email.message import Message
        from io import BytesIO
        error = urllib.error.HTTPError(
            "https://api.github.com/user", 403, "Forbidden", Message(),
            BytesIO(b'{"message":"Resource not accessible by personal access token"}'),
        )
        api = PublisherGitHubAPI("primary-token", "secondary-token", opener=lambda *a, **k: (_ for _ in ()).throw(error))
        with self.assertRaisesRegex(RuntimeError, "resource_not_accessible"):
            api.verify_identity()
        self.assertFalse(api.fallback_used)

    def test_publisher_api_does_not_treat_retry_after_alone_as_rate_limit(self):
        import urllib.error
        from email.message import Message
        from io import BytesIO
        headers = Message()
        headers["Retry-After"] = "30"
        error = urllib.error.HTTPError(
            "https://api.github.com/user", 403, "Forbidden", headers,
            BytesIO(b'{"message":"Forbidden"}'),
        )
        api = PublisherGitHubAPI("primary-token", "secondary-token", opener=lambda *a, **k: (_ for _ in ()).throw(error))
        with self.assertRaisesRegex(RuntimeError, "github_api_http_403_forbidden"):
            api.verify_identity()
        self.assertFalse(api.fallback_used)
    def test_publisher_api_rejects_wrong_secondary_identity(self):
        import urllib.error
        from email.message import Message
        from io import BytesIO
        class Response:
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return b'{"login":"someone-else"}'
        def opener(request, timeout=30):
            if request.get_header("Authorization") == "Bearer primary-token":
                raise urllib.error.HTTPError("https://api.github.com/user", 403, "Forbidden", Message(), BytesIO(b'{"message":"API rate limit exceeded"}'))
            return Response()
        api = PublisherGitHubAPI("primary-token", "secondary-token", opener=opener)
        with self.assertRaisesRegex(RuntimeError, "publisher_fallback_identity_mismatch"):
            api.verify_identity()
        self.assertFalse(api.fallback_used)
    def test_safe_merge_failure_preserves_request_id_without_response_body(self):
        error = RuntimeError(
            "github_api_http_403_forbidden;accepted_permissions=contents=write;"
            "github_request_id=F123:ABCD:9876"
        )
        detail = _safe_merge_failure(error)
        self.assertEqual(
            detail,
            "github_api_http_403_forbidden;accepted_permissions=contents=write;"
            "github_request_id=F123:ABCD:9876",
        )
        self.assertNotIn("private response", detail)

    def test_http_403_diagnostic_classifies_sso_without_leaking_header_url(self):
        import urllib.error
        from email.message import Message

        headers = Message()
        headers["X-GitHub-SSO"] = "required; url=https://example.invalid/secret"
        error = urllib.error.HTTPError(
            "https://api.github.com/repos/owner/repo/pulls/5/reviews",
            403, "Forbidden", headers,
            __import__("io").BytesIO(b'{"message":"Forbidden"}'),
        )
        api = GitHubAPI("token", opener=lambda *args, **kwargs: (_ for _ in ()).throw(error))
        with self.assertRaisesRegex(RuntimeError, "github_api_http_403_sso_authorization_required;github_sso_header_present") as caught:
            api.request("POST", "https://api.github.com/repos/owner/repo/pulls/5/reviews", {"event": "APPROVE"})
        self.assertNotIn("example.invalid", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))

    def test_graphql_errors_use_safe_machine_readable_code(self):
        api = GitHubAPI("token")
        with patch.object(api, "request", return_value=({"errors": [{"message": "private details"}]}, {})):
            with self.assertRaisesRegex(RuntimeError, "^github_graphql_error$"):
                api.graphql("query { viewer { login } }", {})

    def test_execution_requires_explicit_owner_opt_in_before_network(self):
        with self.assertRaisesRegex(RuntimeError, "enabled=true and dry_run=false"):
            execute_gate(object(), "owner/repo", 5, make_policy(), True)

    def test_merge_execution_requests_only_independent_trusted_auditors(self):
        class RequestAPI:
            def __init__(self):
                self.calls = []
            def get(self, path):
                return {"user": {"login": "author"}, "requested_reviewers": [], "head": {"sha": HEAD}}
            def pages(self, path):
                return []
            def request(self, method, url, payload=None):
                self.calls.append((method, url, payload))
                return ({}, {})

        api = RequestAPI()
        with patch.dict("os.environ", {"OPENFOOTY_TASK_EXECUTOR_LOGIN": "executor", "OPENFOOTY_AUDITOR_TOKEN": "backup-auditor-token"}):
            requested = request_auditor_review(
                api, "owner/repo", 5,
                make_policy(auditor_logins=("auditor", "author", "executor")),
            )
        self.assertEqual(requested, ("auditor",))
        self.assertEqual(api.calls[0][0], "POST")
        self.assertEqual(api.calls[0][2], {"reviewers": ["auditor"]})

    def test_verified_independent_auditor_backup_is_requested(self):
        class RequestAPI:
            def __init__(self):
                self.calls = []
            def get(self, path):
                return {"user": {"login": "publisher"}, "requested_reviewers": [], "head": {"sha": HEAD}}
            def pages(self, path):
                return []
            def request(self, method, url, payload=None):
                self.calls.append((method, url, payload))
                return ({}, {})

        api = RequestAPI()
        with patch.dict("os.environ", {"OPENFOOTY_TASK_EXECUTOR_LOGIN": "executor", "OPENFOOTY_AUDITOR_TOKEN": "backup-auditor-token"}):
            requested = request_auditor_review(
                api, "owner/repo", 5,
                make_policy(auditor_logins=("CyGhJa002", "executor")),
            )
        self.assertEqual(requested, ("CyGhJa002",))
        self.assertEqual(api.calls[0][2], {"reviewers": ["CyGhJa002"]})

    def test_missing_auditor_token_does_not_request_an_unverified_reviewer(self):
        class RequestAPI:
            def __init__(self):
                self.calls = []
            def get(self, path):
                return {"user": {"login": "publisher"}, "requested_reviewers": [], "head": {"sha": HEAD}}
            def pages(self, path):
                return []
            def request(self, method, url, payload=None):
                self.calls.append((method, url, payload))
                return ({}, {})

        api = RequestAPI()
        with patch.dict("os.environ", {"OPENFOOTY_TASK_EXECUTOR_LOGIN": "executor"}, clear=True):
            requested = request_auditor_review(
                api, "owner/repo", 5,
                make_policy(auditor_logins=("openfooty-independent-auditor[bot]", "CyGhJa002", "executor")),
            )
        self.assertEqual(requested, ())
        self.assertEqual(api.calls, [])

    def test_execute_gate_separates_review_evidence_and_merge_credentials(self):
        from types import SimpleNamespace

        merge_api = object()
        evidence_api = object()
        policy = make_policy(enabled=True, dry_run=False)
        audit_json = json.dumps({"decision": {"audit_id": "audit-test"}})
        with (
            patch("openfooty_agents.coordinator.github_merge_runtime.request_auditor_review") as request_review,
            patch("openfooty_agents.coordinator.github_merge_runtime.collect_evidence", return_value=make_evidence()) as collect,
            patch("openfooty_agents.coordinator.github_merge_runtime.evaluate_merge", return_value=SimpleNamespace(should_merge=False)),
            patch("openfooty_agents.coordinator.github_merge_runtime.serialize_merge_audit", return_value=audit_json),
            patch("openfooty_agents.coordinator.github_merge_runtime.persist_audit") as persist,
        ):
            result = execute_gate(
                merge_api, "owner/repo", 5, policy, True, ledger_token="ledger-token",
                evidence_api=evidence_api, review_api=evidence_api,
            )
        self.assertFalse(result["merged"])
        request_review.assert_called_once_with(evidence_api, "owner/repo", 5, policy)
        collect.assert_called_once()
        self.assertIs(collect.call_args.kwargs["evidence_api"], evidence_api)
        persist.assert_called_once_with(evidence_api, "owner/repo", 5, audit_json)

    def test_merge_token_failure_never_falls_back_to_publisher_identity(self):
        class FakeAPI:
            def __init__(self, fail=False):
                self.calls = []
                self.fail = fail
            def request(self, method, url, payload=None):
                self.calls.append((method, url, payload))
                if method == "PUT" and self.fail:
                    raise RuntimeError("github_api_http_403_resource_not_accessible;accepted_permissions=pull_requests=write")
                if method == "PUT":
                    return ({"merged": True, "sha": "f" * 40}, {})
                return ({}, {})

        merge_api = FakeAPI(fail=True)
        publisher_api = FakeAPI()
        evidence_api = object()
        policy = make_policy(enabled=True, dry_run=False)
        audit_json = json.dumps({"decision": {"audit_id": "audit-fallback"}})
        with (
            patch("openfooty_agents.coordinator.github_merge_runtime.request_auditor_review"),
            patch("openfooty_agents.coordinator.github_merge_runtime.collect_evidence",
                  return_value=make_evidence()) as collect,
            patch("openfooty_agents.coordinator.github_merge_runtime.evaluate_merge",
                  return_value=__import__("types").SimpleNamespace(should_merge=True, audit_id="audit-fallback")),
            patch("openfooty_agents.coordinator.github_merge_runtime.serialize_merge_audit",
                  return_value=audit_json),
            patch("openfooty_agents.coordinator.github_merge_runtime.persist_audit"),
        ):
            result = execute_gate(
                merge_api, "owner/repo", 5, policy, True, ledger_token="ledger-token",
                evidence_api=evidence_api, review_api=publisher_api,
                merge_fallback_api=publisher_api,
            )
        self.assertFalse(result["merged"])
        self.assertTrue(result["merge_failed"])
        self.assertEqual(result["failure"], "github_api_http_403_resource_not_accessible;accepted_permissions=pull_requests=write")
        self.assertFalse(any(call[0] == "PUT" for call in publisher_api.calls))
        self.assertEqual(sum(call[0] == "PUT" for call in merge_api.calls), 1)
        self.assertEqual(sum(call[0] == "PUT" for call in publisher_api.calls), 0)
        self.assertEqual(collect.call_count, 2)

    def test_non_execute_invocation_is_always_dry_run(self):
        policy = make_policy(enabled=True, dry_run=False)
        fake_api = object()
        with patch("openfooty_agents.coordinator.github_merge_runtime.collect_evidence",
                   return_value=make_evidence()), \
             patch("openfooty_agents.coordinator.github_merge_runtime.persist_audit") as audit:
            result = execute_gate(fake_api, "owner/repo", 5, policy, False)
        self.assertFalse(result["merged"])
        self.assertFalse(result["decision"]["decision"]["should_merge"])
        audit.assert_called_once()

    def test_executor_refreshes_evidence_and_uses_expected_head_sha(self):
        class FakeAPI:
            def __init__(self):
                self.calls = []
            def get(self, path):
                return {"user": {"login": "author"}, "requested_reviewers": [], "head": {"sha": HEAD}}
            def pages(self, path):
                return []
            def request(self, method, url, payload=None):
                self.calls.append((method, url, payload))
                return ({"merged": True, "sha": "f" * 40}, {})

        api = FakeAPI()
        publisher_api = FakeAPI()
        policy = make_policy(enabled=True, dry_run=False)
        with patch("openfooty_agents.coordinator.github_merge_runtime.collect_evidence",
                   return_value=make_evidence()) as collect, \
             patch("openfooty_agents.coordinator.github_merge_runtime.persist_audit"):
            result = execute_gate(
                api, "owner/repo", 5, policy, True, ledger_token="ledger-token",
                evidence_api=publisher_api, review_api=publisher_api,
            )
        self.assertTrue(result["merged"])
        self.assertEqual(collect.call_count, 2)
        merge_call = next(call for call in api.calls if call[0] == "PUT")
        self.assertEqual(merge_call[2]["sha"], HEAD)


    def test_successful_merge_outcome_reports_fresh_revalidated_audit(self):
        from types import SimpleNamespace

        class FakeAPI:
            def __init__(self):
                self.calls = []

            def request(self, method, url, payload=None):
                self.calls.append((method, url, payload))
                if method == "PUT":
                    return ({"merged": True, "sha": "f" * 40}, {})
                return ({}, {})

        api = FakeAPI()
        publisher_api = FakeAPI()
        policy = make_policy(enabled=True, dry_run=False)
        initial = SimpleNamespace(should_merge=True, audit_id="initial-audit")
        fresh = SimpleNamespace(should_merge=True, audit_id="fresh-audit")
        initial_json = json.dumps({"decision": {"audit_id": "initial-audit"}})
        fresh_json = json.dumps({"decision": {"audit_id": "fresh-audit"}})
        with (
            patch("openfooty_agents.coordinator.github_merge_runtime.request_auditor_review"),
            patch("openfooty_agents.coordinator.github_merge_runtime.collect_evidence",
                  side_effect=[make_evidence(), make_evidence()]),
            patch("openfooty_agents.coordinator.github_merge_runtime.evaluate_merge",
                  side_effect=[initial, fresh]),
            patch("openfooty_agents.coordinator.github_merge_runtime.serialize_merge_audit",
                  side_effect=[initial_json, fresh_json]),
            patch("openfooty_agents.coordinator.github_merge_runtime.persist_audit"),
        ):
            result = execute_gate(
                api, "owner/repo", 5, policy, True, ledger_token="ledger-token",
                evidence_api=publisher_api, review_api=publisher_api,
            )

        self.assertTrue(result["merged"])
        self.assertEqual(result["decision"]["decision"]["audit_id"], "fresh-audit")
        outcome = next(
            call[2]["body"] for call in publisher_api.calls
            if call[0] == "POST" and "body" in call[2]
        )
        self.assertIn("fresh-audit", outcome)
        self.assertNotIn("initial-audit", outcome)

    def test_merge_api_failure_is_audited_without_retry_or_raw_error_text(self):
        class FakeAPI:
            def __init__(self):
                self.calls = []
            def get(self, path):
                return {"user": {"login": "author"}, "requested_reviewers": [], "head": {"sha": HEAD}}
            def pages(self, path):
                return []
            def request(self, method, url, payload=None):
                self.calls.append((method, url, payload))
                if method == "PUT":
                    raise RuntimeError("github_api_http_500_http_error;private response body must not be recorded")
                return ({}, {})

        api = FakeAPI()
        publisher_api = FakeAPI()
        policy = make_policy(enabled=True, dry_run=False)
        with patch("openfooty_agents.coordinator.github_merge_runtime.collect_evidence",
                   return_value=make_evidence()), \
             patch("openfooty_agents.coordinator.github_merge_runtime.persist_audit"):
            result = execute_gate(
                api, "owner/repo", 5, policy, True, ledger_token="ledger-token",
                evidence_api=publisher_api, review_api=publisher_api,
            )
        self.assertFalse(result["merged"])
        self.assertTrue(result["merge_failed"])
        self.assertEqual(result["failure"], "github_api_http_500_http_error")
        merge_calls = [call for call in api.calls if call[0] == "PUT"]
        self.assertEqual(len(merge_calls), 1)
        outcome_comment = next(call[2]["body"] for call in publisher_api.calls if call[0] == "POST" and "body" in call[2])
        self.assertIn("github_api_http_500_http_error", outcome_comment)
        self.assertNotIn("private response body", outcome_comment)

    def test_refreshed_evidence_failure_prevents_merge(self):
        class FakeAPI:
            def __init__(self):
                self.calls = []
            def get(self, path):
                return {"user": {"login": "author"}, "requested_reviewers": [], "head": {"sha": HEAD}}
            def pages(self, path):
                return []
            def request(self, method, url, payload=None):
                self.calls.append((method, url, payload))
                return ({}, {})

        api = FakeAPI()
        publisher_api = FakeAPI()
        policy = make_policy(enabled=True, dry_run=False)
        stale = replace(make_evidence(), head_sha="e" * 40)
        with patch("openfooty_agents.coordinator.github_merge_runtime.collect_evidence",
                   side_effect=[make_evidence(), stale]), \
             patch("openfooty_agents.coordinator.github_merge_runtime.persist_audit"):
            result = execute_gate(
                api, "owner/repo", 5, policy, True, ledger_token="ledger-token",
                evidence_api=publisher_api, review_api=publisher_api,
            )
        self.assertFalse(result["merged"])
        self.assertTrue(result["merge_blocked_after_refresh"])
        self.assertFalse(any(call[0] == "PUT" for call in api.calls))


    def test_collect_evidence_prefers_the_review_record_over_the_engineering_copy(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus

        repository = "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"
        checkpoint = ReviewCheckpoint(
            repository=repository, pull_request=5, tested_base_sha=BASE,
            tested_tree_sha=TREE, required_checks=("sandbox-tests",),
            auditor_logins=("auditor",),
        )
        encoded = encode_review_checkpoint(checkpoint)
        tasks = (
            SimpleNamespace(status=TaskStatus.AWAITING_REVIEW, checkpoint=encoded,
                            role="engineering"),
            SimpleNamespace(status=TaskStatus.AWAITING_REVIEW, checkpoint=encoded,
                            role="evidence_review"),
        )

        class FakeAPI:
            token = "test-token"

            def get(self, path):
                if path.endswith("/pulls/5"):
                    return {
                        "state": "open", "draft": False, "merged": False,
                        "base": {"ref": "main", "sha": BASE},
                        "head": {"sha": HEAD}, "user": {"login": "author"},
                    }
                if path.endswith("/branches/main"):
                    return {"commit": {"sha": BASE}}
                if path.endswith(f"/commits/{HEAD}"):
                    return {"commit": {"tree": {"sha": TREE}}}
                if path.endswith(f"/commits/{HEAD}/check-runs?per_page=100"):
                    return {"total_count": 1, "check_runs": [{
                        "name": "sandbox-tests", "head_sha": HEAD,
                        "status": "completed", "conclusion": "success",
                    }]}
                if "/actions/runs?head_sha=" in path:
                    return {"workflow_runs": [{
                        "head_sha": HEAD, "pull_requests": [{"base": {"sha": BASE}}],
                    }]}
                raise AssertionError(f"Unexpected GET: {path}")

            def pages(self, path):
                if path.endswith("/pulls/5/reviews?per_page=100"):
                    return []
                if path.endswith("/pulls/5/files?per_page=100"):
                    return [{"filename": "tests/test_agent_sandbox.py"}]
                raise AssertionError(f"Unexpected page request: {path}")

            def graphql(self, query, variables):
                return {"repository": {"pullRequest": {"reviewThreads": {
                    "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None},
                }}}}

        api = FakeAPI()
        policy = make_policy(
            enabled=True, dry_run=False, allowed_repositories=(repository,),
            required_checks=("sandbox-tests",), auditor_logins=("auditor",),
        )
        with (
            patch("openfooty_agents.coordinator.github_merge_runtime.GitHubContentsLedgerStore.load",
                  return_value=SimpleNamespace(snapshot=SimpleNamespace(tasks=tasks))),
            patch.dict("os.environ", {"OPENFOOTY_TASK_EXECUTOR_LOGIN": "executor"}),
        ):
            evidence = __import__(
                "openfooty_agents.coordinator.github_merge_runtime",
                fromlist=["collect_evidence"],
            ).collect_evidence(api, repository, 5, policy, evidence_api=api)

        self.assertEqual(evidence.head_sha, HEAD)
        self.assertEqual(
            [check.name for check in evidence.checks], ["sandbox-tests"],
        )
        self.assertEqual(evidence.tested_tree_sha, TREE)

    def test_collect_evidence_reads_live_base_and_stale_base_blocks_merge(self):
        from types import SimpleNamespace
        from openfooty_agents.coordinator.review import ReviewCheckpoint, encode_review_checkpoint
        from openfooty_agents.coordinator.scheduler import TaskStatus

        repository = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"
        live_base = "a" * 40
        checkpoint = ReviewCheckpoint(
            repository=repository, pull_request=5, tested_base_sha=BASE,
            tested_tree_sha=TREE, required_checks=("unit-tests",),
            auditor_logins=("auditor",),
        )
        task = SimpleNamespace(
            status=TaskStatus.AWAITING_REVIEW,
            checkpoint=encode_review_checkpoint(checkpoint),
        )

        class FakeAPI:
            token = "test-token"

            def get(self, path):
                if path.endswith("/pulls/5"):
                    return {
                        "state": "open", "draft": False, "merged": False,
                        "base": {"ref": "main", "sha": BASE},
                        "head": {"sha": HEAD}, "user": {"login": "author"},
                    }
                if path.endswith("/branches/main"):
                    return {"commit": {"sha": live_base}}
                if path.endswith(f"/commits/{HEAD}"):
                    return {"commit": {"tree": {"sha": TREE}}}
                if path.endswith(f"/commits/{HEAD}/check-runs?per_page=100"):
                    return {
                        "total_count": 3,
                        "check_runs": [
                            {
                                "name": "unit-tests", "head_sha": HEAD,
                                "status": "completed", "conclusion": "success",
                            },
                            {
                                "name": "reconcile", "head_sha": HEAD,
                                "status": "in_progress", "conclusion": "",
                                "details_url": "https://github.com/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/actions/runs/123/job/1",
                            },
                            {
                                "name": "reconcile", "head_sha": HEAD,
                                "status": "in_progress", "conclusion": "",
                                "details_url": "https://github.com/OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents/actions/runs/124/job/2",
                            },
                        ],
                    }
                if path.endswith("/actions/runs/123"):
                    return {"path": ".github/workflows/merge-reconciliation.yml", "head_sha": HEAD}
                if path.endswith("/actions/runs/124"):
                    return {"path": ".github/workflows/untrusted-reconcile.yml", "head_sha": HEAD}
                if "/contents/.github/workflows/untrusted-reconcile.yml" in path:
                    return {"content": UNPINNED_WORKFLOW_B64, "encoding": "base64"}
                if "/actions/runs?head_sha=" in path:
                    return {"workflow_runs": [{
                        "head_sha": HEAD,
                        "pull_requests": [{"base": {"sha": BASE}}],
                    }]}
                raise AssertionError(f"Unexpected GET: {path}")

            def pages(self, path):
                if path.endswith("/pulls/5/reviews?per_page=100"):
                    return [{
                        "user": {"login": "auditor"}, "state": "APPROVED",
                        "commit_id": HEAD, "submitted_at": "2026-12-09T10:00:00Z",
                    }]
                if path.endswith("/pulls/5/files?per_page=100"):
                    return [{"filename": "src/app.py"}]
                raise AssertionError(f"Unexpected page request: {path}")

            def graphql(self, query, variables):
                return {"repository": {"pullRequest": {"reviewThreads": {
                    "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None},
                }}}}

        api = FakeAPI()
        policy = make_policy(
            enabled=True, dry_run=False, allowed_repositories=(repository,),
            auditor_logins=("auditor",),
        )
        with (
            patch("openfooty_agents.coordinator.github_merge_runtime.GitHubContentsLedgerStore.load",
                  return_value=SimpleNamespace(snapshot=SimpleNamespace(tasks=(task,)))),
            patch.dict("os.environ", {"OPENFOOTY_TASK_EXECUTOR_LOGIN": "executor"}),
        ):
            evidence = __import__(
                "openfooty_agents.coordinator.github_merge_runtime",
                fromlist=["collect_evidence"],
            ).collect_evidence(api, repository, 5, policy, evidence_api=api)

        self.assertEqual(evidence.base_sha, BASE)
        self.assertEqual(evidence.live_base_sha, live_base)
        self.assertTrue(evidence.check_inventory_complete)
        self.assertEqual(
            [check.name for check in evidence.checks],
            ["unit-tests", "reconcile"],
        )
        # The trusted controller's own reconcile job is excluded, but an
        # unrelated check with the same name remains visible and blocking.
        self.assertEqual(
            evidence.checks[-1].status,
            "in_progress",
        )
        decision = __import__(
            "openfooty_agents.coordinator.merge_gate",
            fromlist=["evaluate_merge"],
        ).evaluate_merge(evidence, policy)
        self.assertFalse(decision.should_merge)
        self.assertIn("PR base SHA does not match live base branch head", decision.reasons)

    def test_disabled_example_policy_loads_but_placeholder_policy_cannot_be_enabled(self):
        policy = load_policy("config/merge_policy.example.json", "OpenFooty-Data-Engine/football-prediction-app")
        self.assertFalse(policy.enabled)
        self.assertTrue(policy.dry_run)
        raw = json.loads(Path("config/merge_policy.example.json").read_text())
        raw["enabled"] = True
        raw["auditor_logins"] = ["REPLACE_AUDITOR"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            path.write_text(json.dumps(raw))
            with self.assertRaisesRegex(ValueError, "placeholder"):
                load_policy(str(path), "OpenFooty-Data-Engine/football-prediction-app")


    def test_org_wildcard_policy_covers_new_repositories(self):
        actions = load_policy(
            "config/merge_policy.json",
            "OpenFooty-Data-Engine/OpenFooty-Agent-Actions",
        )
        self.assertEqual(actions.required_checks, ("test",))
        future = load_policy(
            "config/merge_policy.json", "OpenFooty-Data-Engine/new-repository",
        )
        self.assertEqual(future.required_checks, ("test",))
        with self.assertRaisesRegex(ValueError, "not allowlisted"):
            load_policy("config/merge_policy.json", "external/new-repository")


if __name__ == "__main__":
    unittest.main()
