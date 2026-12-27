"""Summarise the shadow parity log before anyone promotes the sidecar.

`AI_RUNTIME=shadow` writes one JSONL record per observed call. Reading them one at
a time answers nothing; this turns them into the table the AI SDK plan asks for: how
many calls agreed, how many diverged, which providers never answered, and whether a
promotion threshold is met.

    python -m openfooty_agents.providers.ai_runtime_parity state/parity.jsonl
    python -m openfooty_agents.providers.ai_runtime_parity state/parity.jsonl \
        --require-identical-rate 0.9

Exit codes: 0 when the threshold is met, 1 when it is not, 2 when the log cannot be
read or contains no usable record. A record that is not valid JSON is counted and
reported rather than ignored, because a silently skipped record is a lost sample.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

VERDICTS = (
    "identical", "differs", "refused", "unavailable",
    "unsupported_provider", "misconfigured",
)
DEFAULT_MIN_IDENTICAL_RATE = 0.9


def read_records(path: str | Path) -> tuple[list[dict[str, Any]], int]:
    """Return the shadow records in a log and how many lines could not be read."""
    records: list[dict[str, Any]] = []
    unreadable = 0
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                unreadable += 1
                continue
            if isinstance(record, dict) and record.get("event") == "ai_runtime_shadow":
                records.append(record)
            else:
                unreadable += 1
    return records, unreadable


def _provider_row(records: list[Mapping[str, Any]]) -> dict[str, Any]:
    counts = {verdict: 0 for verdict in VERDICTS}
    durations: list[int] = []
    for record in records:
        verdict = record.get("parity")
        if verdict in counts:
            counts[verdict] += 1
        duration = record.get("duration_ms")
        if isinstance(duration, int) and not isinstance(duration, bool) and duration >= 0:
            durations.append(duration)
    answered = counts["identical"] + counts["differs"]
    return {
        "calls": len(records),
        "counts": counts,
        "answered": answered,
        "identical_rate": (counts["identical"] / answered) if answered else None,
        "median_duration_ms": sorted(durations)[len(durations) // 2] if durations else None,
    }


def summarise(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Group the records by Python provider and compute the parity figures."""
    by_provider: dict[str, list[Mapping[str, Any]]] = {}
    for record in records:
        provider = record.get("provider")
        key = provider if isinstance(provider, str) and provider else "(unknown)"
        by_provider.setdefault(key, []).append(record)
    providers = {name: _provider_row(group) for name, group in sorted(by_provider.items())}
    total = {verdict: 0 for verdict in VERDICTS}
    answered = 0
    for row in providers.values():
        for verdict in VERDICTS:
            total[verdict] += row["counts"][verdict]
        answered += row["answered"]
    return {
        "providers": providers,
        "total": total,
        "answered": answered,
        "identical_rate": (total["identical"] / answered) if answered else None,
    }


def meets_threshold(identical_rate: float | None, minimum: float) -> bool:
    return identical_rate is not None and identical_rate >= minimum


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai_runtime_parity", description=__doc__)
    parser.add_argument("log", help="path to the JSONL log written by the shadow lane")
    parser.add_argument(
        "--require-identical-rate", type=float, default=DEFAULT_MIN_IDENTICAL_RATE,
        metavar="RATE", help=f"promotion threshold, default {DEFAULT_MIN_IDENTICAL_RATE}",
    )
    parser.add_argument("--json", action="store_true", help="emit one JSON object per run")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        records, unreadable = read_records(arguments.log)
    except (OSError, UnicodeDecodeError) as exc:
        # A log truncated mid-character by a killed process is unreadable in the
        # same way a missing one is, and must not arrive as a traceback.
        print(json.dumps({"ok": False, "error": "parity_log_unreadable", "detail": str(exc)}))
        return 2
    if not records:
        print(json.dumps({
            "ok": False, "error": "parity_log_has_no_records", "unreadable_lines": unreadable,
        }))
        return 2
    summary = summarise(records)
    passed = meets_threshold(summary["identical_rate"], arguments.require_identical_rate)
    if arguments.json:
        print(json.dumps({
            "ok": passed, "log": str(arguments.log), "unreadable_lines": unreadable,
            "required_identical_rate": arguments.require_identical_rate, **summary,
        }, sort_keys=True))
        return 0 if passed else 1
    print(f"{arguments.log}: {len(records)} records, {unreadable} unreadable")
    print(f"{'provider':<20} {'calls':>6} {'identical':>10} {'differs':>8} "
          f"{'refused':>8} {'unavailable':>12} {'rate':>7}")
    for name, row in summary["providers"].items():
        rate = row["identical_rate"]
        print(f"{name:<20} {row['calls']:>6} {row['counts']['identical']:>10} "
              f"{row['counts']['differs']:>8} {row['counts']['refused']:>8} "
              f"{row['counts']['unavailable']:>12} "
              f"{'n/a' if rate is None else f'{rate:.0%}':>7}")
    total_rate = summary["identical_rate"]
    print(
        "identical rate "
        + ("n/a (no call was answered by both lanes)" if total_rate is None else f"{total_rate:.1%}")
        + f" against a required {arguments.require_identical_rate:.0%}: "
        + ("met" if passed else "not met")
    )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
