from __future__ import annotations

import base64
import json
import time
import unittest
from email.message import Message
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from openfooty_agents.coordinator.ledger import LedgerSnapshot, encode_snapshot
from openfooty_agents.integrations.github_ledger import (
    DEFAULT_BRANCH,
    DEFAULT_PATH,
    DEFAULT_REPOSITORY,
    GitHubContentsLedgerStore,
    LedgerConflictError,
    LedgerRateLimitError,
    LedgerAccessError,
    LedgerStoreError,
    LedgerTransportError,
)


class GitHubContentsLedgerStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = GitHubContentsLedgerStore(token="test-token")
        self.snapshot = LedgerSnapshot(tasks=())

    def test_load_decodes_valid_snapshot_and_uses_blob_sha(self):
        encoded = base64.b64encode(encode_snapshot(self.snapshot).encode()).decode()
        with patch.object(self.store, "_request", return_value={
            "type": "file",
            "content": encoded,
            "sha": "blob-sha",
        }) as request:
            version = self.store.load()
        self.assertEqual(version.snapshot, self.snapshot)
        self.assertEqual(version.blob_sha, "blob-sha")
        self.assertIsNone(version.commit_sha)
        request.assert_called_once_with("GET")

    def test_load_reads_the_blob_api_when_the_contents_api_omits_a_large_file(self):
        # The contents API returns an empty content field once a file passes
        # 1 MB, which is how the central task ledger once froze the control plane.
        encoded = base64.b64encode(encode_snapshot(self.snapshot).encode()).decode()
        with patch.object(self.store, "_request", side_effect=[
            {"type": "file", "content": "", "encoding": "none", "sha": "large-blob-sha"},
            {"encoding": "base64", "content": encoded, "sha": "large-blob-sha"},
        ]) as request:
            version = self.store.load()
        self.assertEqual(version.snapshot, self.snapshot)
        self.assertEqual(version.blob_sha, "large-blob-sha")
        self.assertIn("/git/blobs/large-blob-sha", request.call_args.kwargs["endpoint"])

    def test_load_rejects_a_large_file_whose_blob_is_also_empty(self):
        with patch.object(self.store, "_request", side_effect=[
            {"type": "file", "content": "", "sha": "large-blob-sha"},
            {"encoding": "base64", "content": "", "sha": "large-blob-sha"},
        ]):
            with self.assertRaises(LedgerTransportError):
                self.store.load()

    def test_save_requires_expected_blob_sha_and_returns_new_version(self):
        with patch.object(self.store, "_request", return_value={
            "content": {"sha": "new-blob-sha"},
            "commit": {"sha": "new-commit-sha"},
        }) as request:
            version = self.store.save(self.snapshot, "old-blob-sha")
        self.assertEqual(version.blob_sha, "new-blob-sha")
        self.assertEqual(version.commit_sha, "new-commit-sha")
        body = request.call_args.args[1]
        self.assertEqual(body["sha"], "old-blob-sha")
        self.assertEqual(body["branch"], DEFAULT_BRANCH)
        self.assertEqual(
            base64.b64decode(body["content"]).decode(),
            encode_snapshot(self.snapshot),
        )

    def test_save_rejects_missing_expected_sha(self):
        with self.assertRaises(ValueError):
            self.store.save(self.snapshot, "")

    def test_conflict_is_not_silently_retried(self):
        with patch.object(self.store, "_request", side_effect=LedgerConflictError("conflict")) as request:
            with self.assertRaises(LedgerConflictError):
                self.store.save(self.snapshot, "old-blob-sha")
        request.assert_called_once()


    def test_mutable_ledger_reads_are_never_served_from_cycle_cache(self):
        class Response:
            headers = Message()
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self):
                return json.dumps({"type": "file", "content": "", "sha": "blob"}).encode()

        with patch("openfooty_agents.integrations.github_ledger.urlopen", return_value=Response()) as request:
            self.store._request("GET")
            self.store._request("GET")
        self.assertEqual(request.call_count, 2)
        self.assertEqual(self.store.governor.snapshot()["cached_reads"], 0)

    def test_primary_rate_limit_403_is_classified_as_deferred_rate_limit(self):
        headers = Message()
        headers["X-RateLimit-Remaining"] = "0"
        headers["X-RateLimit-Reset"] = str(int(time.time()) + 90)
        error = HTTPError("https://api.github.com", 403, "rate limited", headers, None)
        with patch("openfooty_agents.integrations.github_ledger.urlopen", side_effect=error):
            with self.assertRaises(LedgerRateLimitError) as caught:
                self.store.load()
        self.assertGreater(caught.exception.retry_after_seconds, 0)

    def test_retry_after_alone_does_not_turn_permission_403_into_rate_limit(self):
        headers = Message()
        headers["Retry-After"] = "30"
        error = HTTPError("https://api.github.com", 403, "forbidden", headers, None)
        with patch("openfooty_agents.integrations.github_ledger.urlopen", side_effect=error):
            with self.assertRaises(LedgerAccessError):
                self.store.load()

    def test_422_validation_failure_is_not_retried_as_a_cas_conflict(self):
        headers = Message()
        error = HTTPError("https://api.github.com", 422, "validation failed", headers, None)
        with patch("openfooty_agents.integrations.github_ledger.urlopen", side_effect=error):
            with self.assertRaises(LedgerStoreError) as caught:
                self.store.save(self.snapshot, "old-blob-sha")
        self.assertNotIsInstance(caught.exception, LedgerConflictError)

    def test_load_json_document_decodes_auxiliary_state_and_blob_sha(self):
        document = {"version": 1, "cooldowns": {"publisher": 1234.0}}
        encoded = base64.b64encode(
            json.dumps(document).encode()
        ).decode()
        store = GitHubContentsLedgerStore(token="test-token", path="state/github-api-cooldowns.json")
        with patch.object(store, "_request", return_value={
            "type": "file", "content": encoded, "sha": "state-blob-sha"
        }) as request:
            loaded, blob_sha = store.load_json_document()
        self.assertEqual(loaded, document)
        self.assertEqual(blob_sha, "state-blob-sha")
        request.assert_called_once_with("GET")

    def test_load_json_document_treats_only_missing_file_as_empty(self):
        store = GitHubContentsLedgerStore(token="test-token", path="state/github-api-cooldowns.json")
        with patch.object(store, "_request", side_effect=LedgerAccessError("GitHub denied ledger access (HTTP 404)")):
            self.assertEqual(store.load_json_document(), ({}, None))
        with patch.object(store, "_request", side_effect=LedgerAccessError("GitHub denied ledger access (HTTP 403)")):
            with self.assertRaises(LedgerAccessError):
                store.load_json_document()

    def test_save_json_document_uses_expected_blob_sha_for_compare_and_swap(self):
        store = GitHubContentsLedgerStore(token="test-token", path="state/github-api-cooldowns.json")
        with patch.object(store, "_request", return_value={"content": {"sha": "new-state-sha"}}) as request:
            blob_sha = store.save_json_document({"version": 1, "cooldowns": {}}, "old-state-sha")
        self.assertEqual(blob_sha, "new-state-sha")
        body = request.call_args.args[1]
        self.assertEqual(body["sha"], "old-state-sha")
        self.assertEqual(body["branch"], DEFAULT_BRANCH)
        self.assertEqual(
            base64.b64decode(body["content"]).decode(),
            __import__("json").dumps({"version": 1, "cooldowns": {}}, sort_keys=True, separators=(",", ":")),
        )

    def test_restricts_storage_to_private_central_repository(self):
        with self.assertRaises(ValueError):
            GitHubContentsLedgerStore(token="test-token", repository="someone/other-repo")

    def test_token_is_required(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(ValueError):
                GitHubContentsLedgerStore(token="")

    def test_load_rejects_malformed_stored_ledger(self):
        encoded = base64.b64encode(b'{"version":99,"tasks":[],"claims":[]}').decode()
        with patch.object(self.store, "_request", return_value={
            "type": "file", "content": encoded, "sha": "blob-sha"
        }):
            with self.assertRaises(LedgerStoreError):
                self.store.load()

    def test_transient_5xx_is_retried_then_succeeds(self):
        class Response:
            headers = Message()
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self):
                return json.dumps({"type": "file", "content": "", "sha": "blob"}).encode()

        error = HTTPError("https://api.github.com", 502, "bad gateway", Message(), None)
        with patch(
            "openfooty_agents.integrations.github_ledger.urlopen",
            side_effect=[error, Response()],
        ) as request, patch("openfooty_agents.integrations.github_ledger.time.sleep") as sleep:
            payload = self.store._request("GET")
        self.assertEqual(payload["sha"], "blob")
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once()

    def test_transient_5xx_exhausts_bounded_retries(self):
        error = HTTPError("https://api.github.com", 503, "unavailable", Message(), None)
        with patch(
            "openfooty_agents.integrations.github_ledger.urlopen",
            side_effect=error,
        ) as request, patch("openfooty_agents.integrations.github_ledger.time.sleep"):
            with self.assertRaises(LedgerTransportError):
                self.store._request("GET")
        self.assertEqual(request.call_count, 3)

    def test_connection_failure_is_retried_then_succeeds(self):
        class Response:
            headers = Message()
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self):
                return json.dumps({"type": "file", "content": "", "sha": "blob"}).encode()

        with patch(
            "openfooty_agents.integrations.github_ledger.urlopen",
            side_effect=[URLError("connection reset"), Response()],
        ) as request, patch("openfooty_agents.integrations.github_ledger.time.sleep"):
            payload = self.store._request("GET")
        self.assertEqual(payload["sha"], "blob")
        self.assertEqual(request.call_count, 2)



if __name__ == "__main__":
    unittest.main()
