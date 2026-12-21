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
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence


@dataclass(frozen=True)
class DatasetMismatch:
    """One dataset whose header the consumer cannot read."""

    dataset: str
    path: str
    expected: tuple[str, ...]
    actual: tuple[str, ...]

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
        return (
            f"{self.dataset} has {len(self.actual)} columns, consumer expects "
            f"{len(self.expected)}: {detail}"
        )


@dataclass(frozen=True)
class SnapshotReport:
    """Result of comparing a snapshot directory with the consumer schema."""

    data_dir: str
    checked: tuple[str, ...]
    missing_files: tuple[str, ...]
    mismatches: tuple[DatasetMismatch, ...]

    @property
    def compatible(self) -> bool:
        return not self.missing_files and not self.mismatches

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
                }
                for item in self.mismatches
            ],
        }

    def error_line(self, *, artifact: str = "", producer_sha: str = "",
                   engine_sha: str = "") -> str:
        """One line a workflow log can carry without the reader opening a traceback."""
        problems = []
        if self.missing_files:
            problems.append(f"missing {list(self.missing_files)}")
        problems.extend(item.describe() for item in self.mismatches)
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
                   datasets: Iterable[str]) -> SnapshotReport:
    """Compare every requested dataset header in ``data_dir`` with ``schemas``."""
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
            mismatches.append(mismatch)
    return SnapshotReport(
        data_dir=str(root), checked=tuple(checked),
        missing_files=tuple(missing), mismatches=tuple(mismatches),
    )
