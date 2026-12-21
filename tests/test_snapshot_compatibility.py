import tempfile
import unittest
from pathlib import Path

from openfooty_agents.integrations.snapshot_compatibility import (
    check_snapshot,
    compare_headers,
    engine_read_probe,
    read_header,
)

SCHEMAS = {
    "fixtures": ("fixture_id", "venue", "venue_id", "record_hash"),
    "teams": ("team_id", "name", "record_hash"),
    "seasons": ("season_id", "season_name", "record_hash"),
}


def _write(root: Path, name: str, header: str) -> None:
    (root / name).write_text(header + "\na,b,c\n", encoding="utf-8")


class HeaderComparisonTests(unittest.TestCase):
    def test_identical_headers_are_compatible(self):
        self.assertIsNone(
            compare_headers("fixtures", "f.csv", SCHEMAS["fixtures"], SCHEMAS["fixtures"])
        )

    def test_missing_columns_are_named(self):
        mismatch = compare_headers(
            "fixtures", "f.csv", SCHEMAS["fixtures"], ("fixture_id", "venue", "record_hash"),
        )
        self.assertIsNotNone(mismatch)
        self.assertEqual(mismatch.missing, ("venue_id",))
        self.assertEqual(mismatch.unexpected, ())
        self.assertFalse(mismatch.order_differs)
        self.assertIn("missing ['venue_id']", mismatch.describe())

    def test_unexpected_columns_are_named(self):
        mismatch = compare_headers(
            "teams", "t.csv", SCHEMAS["teams"], ("team_id", "name", "record_hash", "extra"),
        )
        self.assertEqual(mismatch.unexpected, ("extra",))

    def test_reordered_columns_are_reported_as_order_only(self):
        mismatch = compare_headers(
            "teams", "t.csv", SCHEMAS["teams"], ("name", "team_id", "record_hash"),
        )
        self.assertEqual(mismatch.missing, ())
        self.assertEqual(mismatch.unexpected, ())
        self.assertTrue(mismatch.order_differs)
        self.assertIn("different order", mismatch.describe())

    def test_read_header_tolerates_bom_and_missing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bom.csv").write_text("\ufeffa,b\n1,2\n", encoding="utf-8")
            self.assertEqual(read_header(root / "bom.csv"), ("a", "b"))
            self.assertEqual(read_header(root / "absent.csv"), ())


class SnapshotCheckTests(unittest.TestCase):
    def test_matching_snapshot_is_compatible(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, header in SCHEMAS.items():
                _write(root, f"{name}.csv", ",".join(header))
            report = check_snapshot(root, SCHEMAS, SCHEMAS)
            self.assertTrue(report.compatible)
            self.assertEqual(report.checked, tuple(SCHEMAS))
            self.assertEqual(report.summary()["mismatches"], [])

    def test_legacy_fixtures_header_names_the_producer_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write(root, "teams.csv", ",".join(SCHEMAS["teams"]))
            _write(root, "seasons.csv", ",".join(SCHEMAS["seasons"]))
            _write(root, "fixtures.csv", "fixture_id,venue,record_hash")
            report = check_snapshot(root, SCHEMAS, SCHEMAS)
            self.assertFalse(report.compatible)
            self.assertEqual([item.dataset for item in report.mismatches], ["fixtures"])
            line = report.error_line(
                artifact="openfooty-csv-1", producer_sha="a" * 40, engine_sha="b" * 40,
            )
            self.assertIn("fixtures has 3 columns, consumer expects 4", line)
            self.assertIn("missing ['venue_id']", line)
            self.assertIn("producer aaaaaaaaaaaa", line)
            self.assertIn("consumer bbbbbbbbbbbb", line)
            self.assertIn("Re-run the producer workflow", line)

    def test_missing_and_empty_files_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write(root, "teams.csv", ",".join(SCHEMAS["teams"]))
            (root / "seasons.csv").write_text("", encoding="utf-8")
            report = check_snapshot(root, SCHEMAS, ("teams", "seasons", "fixtures"))
            self.assertFalse(report.compatible)
            self.assertEqual(report.missing_files, ("seasons.csv", "fixtures.csv"))
            self.assertIn("missing ['seasons.csv', 'fixtures.csv']", report.error_line())

    def test_unknown_dataset_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                check_snapshot(directory, SCHEMAS, ("results",))


if __name__ == "__main__":
    unittest.main()


class EngineProbeTests(unittest.TestCase):
    """A differing header only blocks the run when the engine cannot read it."""

    def _snapshot(self, root: Path) -> Path:
        _write(root, "fixtures.csv", "fixture_id,venue,record_hash")
        return root

    def test_a_header_the_engine_widens_is_a_warning_not_a_failure(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = self._snapshot(Path(scratch))
            report = check_snapshot(
                root, SCHEMAS, ("fixtures",), can_read=lambda path, dataset: None,
            )

        self.assertTrue(report.compatible)
        self.assertEqual(report.blocking, ())
        self.assertEqual([item.dataset for item in report.migrated], ["fixtures"])
        self.assertIn("readable: the engine widens this legacy header",
                      report.migrated[0].describe())
        self.assertEqual(report.summary()["migrated_datasets"], ["fixtures"])
        self.assertTrue(report.summary()["mismatches"][0]["migrated"])

    def test_a_header_the_engine_refuses_still_fails_and_quotes_the_engine(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = self._snapshot(Path(scratch))
            report = check_snapshot(
                root, SCHEMAS, ("fixtures",),
                can_read=lambda path, dataset: "ValueError: Invalid header in fixtures.csv",
            )

        self.assertFalse(report.compatible)
        self.assertEqual(len(report.blocking), 1)
        self.assertIn("engine refused it: ValueError", report.blocking[0].describe())
        self.assertIn("missing ['venue_id']", report.error_line())

    def test_without_a_probe_a_differing_header_blocks(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = self._snapshot(Path(scratch))
            report = check_snapshot(root, SCHEMAS, ("fixtures",))

        self.assertFalse(report.compatible)
        self.assertEqual(report.migrated, ())
        self.assertNotIn("engine refused it", report.blocking[0].describe())

    def test_the_probe_does_not_rewrite_the_snapshot(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = self._snapshot(Path(scratch))
            original = (root / "fixtures.csv").read_bytes()
            engine_read_probe(str(root / "fixtures.csv"), "fixtures")

            self.assertEqual((root / "fixtures.csv").read_bytes(), original)
