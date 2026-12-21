"""Cross-repository snapshot compatibility for canonical CSV artifacts.

The completion pipeline consumes a snapshot produced by another repository.
The consumer validates CSV headers by exact equality, so a producer that
predates a schema change is unreadable, and the failure surfaces deep inside
the producer's own reader as a bare ``ValueError`` traceback. This module makes
that dependency explicit: it compares the snapshot headers with the schema the
installed consumer expects and names every difference.
"""
from __future__ import annotations

import csv
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence


@dataclass(frozen=True)
class DatasetMismatch:
    """One dataset whose header the consumer cannot read."""

    dataset: str
    path: str
    expected: tuple[str, ...]
    actual: tuple[str, ...]
    migrated: bool = False
    unreadable_reason: str = ""

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(column for column in self.expected if column not in self.actual)

    @property
    def unexpected(self) -> tuple[str, ...]:
        return tuple(column for column in self.actual if column not in self.expected)

    @property
    def order_differs(self) -> bool:
        """True when the columns match as a set but not as an ordered header."""
        return not self.missing and not self.unexpected and self.actual != self.expected

    def describe(self) -> str:
        if self.missing or self.unexpected:
            parts = []
            if self.missing:
                parts.append(f"missing {list(self.missing)}")
            if self.unexpected:
                parts.append(f"unexpected {list(self.unexpected)}")
            detail = "; ".join(parts)
        else:
            detail = "same columns in a different order"
        if self.migrated:
            suffix = " (readable: the engine widens this legacy header)"
        elif self.unreadable_reason:
            suffix = f" (engine refused it: {self.unreadable_reason})"
        else:
            suffix = ""
        return (
            f"{self.dataset} has {len(self.actual)} columns, consumer expects "
            f"{len(self.expected)}: {detail}{suffix}"
        )


@dataclass(frozen=True)
class SnapshotReport:
    """Result of comparing a snapshot directory with the consumer schema."""

    data_dir: str
    checked: tuple[str, ...]
    missing_files: tuple[str, ...]
    mismatches: tuple[DatasetMismatch, ...]

    @property
    def blocking(self) -> tuple[DatasetMismatch, ...]:
        """Mismatches the engine cannot absorb; a differing header it migrates is fine."""
        return tuple(item for item in self.mismatches if not item.migrated)

    @property
    def migrated(self) -> tuple[DatasetMismatch, ...]:
        return tuple(item for item in self.mismatches if item.migrated)

    @property
    def compatible(self) -> bool:
        return not self.missing_files and not self.blocking

    def summary(self) -> dict:
        return {
            "data_dir": self.data_dir,
            "checked": list(self.checked),
            "missing_files": list(self.missing_files),
            "mismatches": [
                {
                    "dataset": item.dataset,
                    "path": item.path,
                    "expected_columns": len(item.expected),
                    "actual_columns": len(item.actual),
                    "missing": list(item.missing),
                    "unexpected": list(item.unexpected),
                    "order_differs": item.order_differs,
                    "migrated": item.migrated,
                }
                for item in self.mismatches
            ],
            "migrated_datasets": [item.dataset for item in self.migrated],
        }

    def error_line(self, *, artifact: str = "", producer_sha: str = "",
                   engine_sha: str = "") -> str:
        """One line a workflow log can carry without the reader opening a traceback."""
        problems = []
        if self.missing_files:
            problems.append(f"missing {list(self.missing_files)}")
        problems.extend(item.describe() for item in self.blocking)
        where = []
        if artifact:
            where.append(f"artifact {artifact}")
        if producer_sha:
            where.append(f"producer {producer_sha[:12]}")
        if engine_sha:
            where.append(f"consumer {engine_sha[:12]}")
        location = f" ({', '.join(where)})" if where else ""
        return (
            f"Snapshot {self.data_dir} is not readable by the installed engine"
            f"{location}: {'; '.join(problems)}. The producer predates the schema the"
            " consumer validates by exact header, so the consumer cannot read it."
            " Re-run the producer workflow at the consumer commit before building the queue."
        )


def read_header(path: str | Path) -> tuple[str, ...]:
    """Return the CSV header of ``path``, or an empty tuple when it has none."""
    try:
        with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
            row = next(csv.reader(handle), None)
    except OSError:
        return ()
    if not row:
        return ()
    return tuple(cell.strip() for cell in row)


def compare_headers(dataset: str, path: str, expected: Sequence[str],
                    actual: Sequence[str]) -> DatasetMismatch | None:
    """Return the mismatch for one dataset, or None when the header is readable."""
    expected_tuple = tuple(expected)
    actual_tuple = tuple(actual)
    if actual_tuple == expected_tuple:
        return None
    return DatasetMismatch(
        dataset=dataset, path=path,
        expected=expected_tuple, actual=actual_tuple,
    )


def check_snapshot(data_dir: str | Path, schemas: Mapping[str, Sequence[str]],
                   datasets: Iterable[str],
                   can_read: Callable[[str, str], str | None] | None = None,
                   ) -> SnapshotReport:
    """Compare every requested dataset header in ``data_dir`` with ``schemas``.

    A differing header is only a failure when the consumer cannot read the file.
    ``can_read`` answers that question authoritatively; pass the engine probe so
    a legacy header the engine widens is reported instead of blocking the run.
    """
    root = Path(data_dir)
    checked: list[str] = []
    missing: list[str] = []
    mismatches: list[DatasetMismatch] = []
    for dataset in datasets:
        expected = schemas.get(dataset)
        if expected is None:
            raise ValueError(f"No consumer schema is defined for dataset {dataset}")
        path = root / f"{dataset}.csv"
        checked.append(dataset)
        if not path.is_file() or path.stat().st_size == 0:
            missing.append(f"{dataset}.csv")
            continue
        mismatch = compare_headers(dataset, str(path), expected, read_header(path))
        if mismatch is not None:
            if can_read is None:
                mismatches.append(mismatch)
                continue
            reason = can_read(str(path), dataset)
            mismatch = replace(mismatch, migrated=reason is None, unreadable_reason=reason or "")
            mismatches.append(mismatch)
    return SnapshotReport(
        data_dir=str(root), checked=tuple(checked),
        missing_files=tuple(missing), mismatches=tuple(mismatches),
    )


def engine_read_probe(path: str, dataset: str) -> str | None:
    """Ask the installed engine whether it can read ``path``; None means it can.

    The file is copied first: the engine widens a legacy header in place, and the
    caller's snapshot should not be rewritten by a check.
    """
    try:
        from openfooty.csv_store import CsvStore
    except Exception as exc:  # noqa: BLE001 - a missing engine is a named refusal
        return f"engine_unavailable: {type(exc).__name__}"
    with tempfile.TemporaryDirectory() as scratch:
        staged = Path(scratch) / f"{dataset}.csv"
        shutil.copyfile(path, staged)
        try:
            CsvStore(scratch).read(dataset)
        except Exception as exc:  # noqa: BLE001 - the engine's refusal is the answer
            return f"{type(exc).__name__}: {exc}"
    return None
