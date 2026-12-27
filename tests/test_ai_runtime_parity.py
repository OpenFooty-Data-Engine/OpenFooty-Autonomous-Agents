"""The parity summary decides whether the sidecar may be promoted."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from openfooty_agents.providers import ai_runtime_parity
from openfooty_agents.providers.ai_runtime_parity import (
    main as parity_main,
    meets_threshold,
    read_records,
    summarise,
)


def record(provider: str, parity: str, duration: int = 10, **extra) -> dict:
    return {
        "event": "ai_runtime_shadow", "provider": provider, "parity": parity,
        "duration_ms": duration, "model": "m", "mode": "text",
        **extra,
    }


class ReadRecordsTests(unittest.TestCase):
    def test_only_shadow_records_are_counted_and_bad_lines_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "parity.jsonl"
            path.write_text("\n".join([
                json.dumps(record("gemini", "identical")),
                "not json",
                json.dumps({"event": "something_else"}),
                "",
                json.dumps(record("nvidia", "differs")),
            ]), encoding="utf-8")
            records, unreadable = read_records(path)
        self.assertEqual([item["provider"] for item in records], ["gemini", "nvidia"])
        self.assertEqual(unreadable, 2)

    def test_an_unreadable_log_is_a_diagnostic(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            status = parity_main(["/nonexistent/parity.jsonl"])
        self.assertEqual(status, 2)
        self.assertEqual(json.loads(buffer.getvalue())["error"], "parity_log_unreadable")


class SummaryTests(unittest.TestCase):
    def test_the_rate_is_identical_over_answered_calls_only(self) -> None:
        summary = summarise([
            record("gemini", "identical"),
            record("gemini", "identical"),
            record("gemini", "differs"),
            record("gemini", "unavailable"),
            record("gemini", "refused"),
        ])
        row = summary["providers"]["gemini"]
        self.assertEqual(row["calls"], 5)
        self.assertEqual(row["answered"], 3)
        self.assertAlmostEqual(row["identical_rate"], 2 / 3)
        self.assertEqual(row["counts"]["unavailable"], 1)
        self.assertEqual(row["counts"]["refused"], 1)

    def test_a_provider_that_never_answered_has_no_rate(self) -> None:
        summary = summarise([record("cloudflare", "unavailable")])
        self.assertIsNone(summary["providers"]["cloudflare"]["identical_rate"])
        self.assertIsNone(summary["identical_rate"])

    def test_providers_are_summarised_separately(self) -> None:
        summary = summarise([
            record("gemini", "identical"), record("nvidia", "differs"),
            record("nvidia", "differs"),
        ])
        self.assertEqual(summary["providers"]["gemini"]["counts"]["identical"], 1)
        self.assertEqual(summary["providers"]["nvidia"]["counts"]["differs"], 2)
        self.assertAlmostEqual(summary["providers"]["nvidia"]["identical_rate"], 0.0)
        self.assertAlmostEqual(summary["identical_rate"], 1 / 3)

    def test_the_median_duration_ignores_a_missing_value(self) -> None:
        summary = summarise([
            record("gemini", "identical", 10), record("gemini", "identical", 40),
            {"event": "ai_runtime_shadow", "provider": "gemini", "parity": "identical"},
        ])
        self.assertEqual(summary["providers"]["gemini"]["median_duration_ms"], 40)

    def test_an_unknown_parity_verdict_still_counts_as_a_call(self) -> None:
        summary = summarise([record("gemini", "invented")])
        self.assertEqual(summary["providers"]["gemini"]["calls"], 1)
        self.assertIsNone(summary["providers"]["gemini"]["identical_rate"])

    def test_the_threshold_is_inclusive(self) -> None:
        self.assertTrue(meets_threshold(0.9, 0.9))
        self.assertFalse(meets_threshold(0.89, 0.9))
        self.assertFalse(meets_threshold(None, 0.0))


class CommandTests(unittest.TestCase):
    def _log(self, directory: str, records: list[dict]) -> Path:
        path = Path(directory) / "parity.jsonl"
        path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
        return path

    def test_a_met_threshold_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._log(directory, [record("gemini", "identical")] * 9 + [record("gemini", "differs")])
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                status = parity_main([str(path), "--require-identical-rate", "0.9"])
        self.assertEqual(status, 0)
        self.assertIn("met", buffer.getvalue())
        self.assertIn("gemini", buffer.getvalue())

    def test_an_unmet_threshold_exits_one(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._log(directory, [record("gemini", "differs")] * 5)
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                status = parity_main([str(path), "--require-identical-rate", "0.5"])
        self.assertEqual(status, 1)
        self.assertIn("not met", buffer.getvalue())

    def test_json_output_carries_the_same_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._log(directory, [record("gemini", "identical")])
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                status = parity_main([str(path), "--json"])
        payload = json.loads(buffer.getvalue())
        self.assertEqual(status, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["total"]["identical"], 1)
        self.assertEqual(payload["required_identical_rate"], ai_runtime_parity.DEFAULT_MIN_IDENTICAL_RATE)

    def test_a_log_that_is_not_utf8_is_a_diagnostic_not_a_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "parity.jsonl"
            path.write_bytes(b'{"event": "ai_runtime_shadow"}\n\xff\xfe truncated mid-character\n')
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                status = parity_main([str(path)])
        self.assertEqual(status, 2)
        self.assertEqual(json.loads(buffer.getvalue())["error"], "parity_log_unreadable")

    def test_an_empty_log_is_refused_rather_than_read_as_perfect(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "parity.jsonl"
            path.write_text("", encoding="utf-8")
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                status = parity_main([str(path)])
        self.assertEqual(status, 2)
        self.assertEqual(json.loads(buffer.getvalue())["error"], "parity_log_has_no_records")


if __name__ == "__main__":
    unittest.main()
