"""A pending review must not repeat the full evidence read while nothing moved."""
from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import patch

from openfooty_agents.coordinator.ledger import LedgerSnapshot
from openfooty_agents.coordinator.review import (
    ReviewCheckpoint,
    decode_review_checkpoint,
    encode_review_checkpoint,
    reconcile_review_once,
)
from openfooty_agents.coordinator.scheduler import TaskStatus
from openfooty_agents.integrations.github_completion import GitHubCompletionEvidenceReader
from tests.test_runtime_cycle import (
    REPOSITORY, MemoryStore, checkpoint, task, valid_evidence,
)

HEAD = "d" * 40
DIGEST = "a1" * 32


def pull(state="open", head=HEAD, updated="2026-12-13T10:00:00Z", merged=None):
    return {
        "state": state, "updated_at": updated, "merged_at": merged,
        "head": {"sha": head},
    }


def checks(*runs):
    return {"total_count": len(runs), "check_runs": [
        {"name": name, "status": status, "conclusion": conclusion}
        for name, status, conclusion in runs
    ]}


class VerdictDigestTests(unittest.TestCase):
    """The fingerprint must move for every fact that can change a verdict."""

    def digest(self, pull_payload, checks_payload):
        reader = GitHubCompletionEvidenceReader("read-only-token")
        with patch.object(reader, "_request", side_effect=[pull_payload, checks_payload]):
            return reader.verdict_digest(repository=REPOSITORY, pull_request=42)

    def test_identical_evidence_gives_the_same_fingerprint(self):
        runs = checks(("unit-tests", "completed", "success"))
        self.assertEqual(
            self.digest(pull(), runs),
            self.digest(pull(), checks(("unit-tests", "completed", "success"))),
        )

    def test_a_new_review_or_comment_moves_the_fingerprint(self):
        runs = checks(("unit-tests", "completed", "success"))
        self.assertNotEqual(
            self.digest(pull(), runs),
            self.digest(pull(updated="2026-12-13T10:05:00Z"), runs),
        )

    def test_a_new_head_moves_the_fingerprint(self):
        self.assertNotEqual(
            self.digest(pull(), checks(("unit-tests", "completed", "success"))),
            self.digest(pull(head="e" * 40), checks(("unit-tests", "completed", "success"))),
        )

    def test_a_check_rerun_moves_the_fingerprint_without_a_new_pull_update(self):
        self.assertNotEqual(
            self.digest(pull(), checks(("unit-tests", "completed", "failure"))),
            self.digest(pull(), checks(("unit-tests", "completed", "success"))),
        )

    def test_a_merge_moves_the_fingerprint(self):
        self.assertNotEqual(
            self.digest(pull(), checks(("unit-tests", "completed", "success"))),
            self.digest(
                pull(state="closed", merged="2026-12-13T10:01:00Z"),
                checks(("unit-tests", "completed", "success")),
            ),
        )

    def test_an_unreadable_payload_returns_no_fingerprint(self):
        self.assertIsNone(self.digest({"state": "open"}, checks()))


class CheckpointDigestCodecTests(unittest.TestCase):
    def test_a_checkpoint_without_a_digest_still_decodes(self):
        # Checkpoints written before the fingerprint existed must keep working.
        raw = checkpoint()
        self.assertNotIn("observed_digest", raw)
        self.assertEqual(decode_review_checkpoint(raw).observed_digest, "")

    def test_the_digest_survives_a_round_trip(self):
        original = decode_review_checkpoint(checkpoint())
        encoded = encode_review_checkpoint(replace(original, observed_digest=DIGEST))
        self.assertEqual(decode_review_checkpoint(encoded).observed_digest, DIGEST)

    def test_a_malformed_digest_is_rejected(self):
        original = decode_review_checkpoint(checkpoint())
        with self.assertRaises(ValueError):
            encode_review_checkpoint(replace(original, observed_digest="not-a-digest"))


class UnchangedSettlementTests(unittest.TestCase):
    def setUp(self):
        base = decode_review_checkpoint(checkpoint())
        self.checkpoint = encode_review_checkpoint(replace(
            base, observed_head_sha=HEAD, observed_digest=DIGEST,
        ))

    def test_an_unchanged_pull_request_skips_the_full_read(self):
        reads = []

        class Reader:
            def checks_incomplete(self, **_):
                return False

            def verdict_digest(self, **_):
                return DIGEST

            def read(self, **kwargs):
                reads.append(kwargs)
                return valid_evidence()

        store = MemoryStore(LedgerSnapshot((task(
            "task-review", 1, TaskStatus.AWAITING_REVIEW, self.checkpoint,
        ),)))
        result = reconcile_review_once(store, Reader())
        self.assertEqual(reads, [])
        self.assertEqual(result.pending_task_ids, ("task-review",))

    def test_a_moved_fingerprint_forces_the_full_read(self):
        reads = []

        class Reader:
            def checks_incomplete(self, **_):
                return False

            def verdict_digest(self, **_):
                return "b2" * 32

            def read(self, **kwargs):
                reads.append(kwargs)
                return valid_evidence()

        store = MemoryStore(LedgerSnapshot((task(
            "task-review", 1, TaskStatus.AWAITING_REVIEW, self.checkpoint,
        ),)))
        reconcile_review_once(store, Reader())
        self.assertEqual(len(reads), 1)

    def test_an_unreadable_probe_never_skips(self):
        reads = []

        class Reader:
            def checks_incomplete(self, **_):
                return False

            def verdict_digest(self, **_):
                raise RuntimeError("rate limited")

            def read(self, **kwargs):
                reads.append(kwargs)
                return valid_evidence()

        store = MemoryStore(LedgerSnapshot((task(
            "task-review", 1, TaskStatus.AWAITING_REVIEW, self.checkpoint,
        ),)))
        reconcile_review_once(store, Reader())
        self.assertEqual(len(reads), 1)

    def test_a_reader_without_a_probe_keeps_reading(self):
        reads = []

        class Reader:
            def checks_incomplete(self, **_):
                return False

            def read(self, **kwargs):
                reads.append(kwargs)
                return valid_evidence()

        store = MemoryStore(LedgerSnapshot((task(
            "task-review", 1, TaskStatus.AWAITING_REVIEW, self.checkpoint,
        ),)))
        reconcile_review_once(store, Reader())
        self.assertEqual(len(reads), 1)


if __name__ == "__main__":
    unittest.main()
