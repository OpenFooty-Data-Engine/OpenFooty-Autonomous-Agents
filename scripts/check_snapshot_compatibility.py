"""Verify a canonical snapshot is readable by the installed engine before use.

The completion queue validates CSV headers by exact equality, so a snapshot
produced before a schema change fails deep inside the engine reader. This check
runs first and names the drift instead.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from openfooty_agents.integrations.snapshot_compatibility import (
    check_snapshot,
    engine_read_probe,
)


def _consumer_schemas() -> dict[str, tuple[str, ...]]:
    from openfooty.schemas import SCHEMAS

    return {name: tuple(columns) for name, columns in SCHEMAS.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--datasets", default="teams,seasons,fixtures")
    parser.add_argument("--artifact", default="")
    parser.add_argument("--producer-sha", default="")
    parser.add_argument("--engine-sha", default="")
    arguments = parser.parse_args(argv)

    try:
        schemas = _consumer_schemas()
    except Exception as exc:  # noqa: BLE001 - a missing engine is a named refusal
        print(json.dumps({
            "ok": False, "error": "consumer_schema_unavailable",
            "reason": type(exc).__name__,
        }, sort_keys=True))
        print("::error::The installed engine does not expose openfooty.schemas.SCHEMAS; "
              "install the engine before checking the snapshot.")
        return 1

    datasets = tuple(name.strip() for name in arguments.datasets.split(",") if name.strip())
    if not datasets:
        print(json.dumps({"ok": False, "error": "no_datasets_requested"}, sort_keys=True))
        return 2
    if not Path(arguments.data_dir).is_dir():
        print(json.dumps({
            "ok": False, "error": "snapshot_directory_missing",
            "data_dir": arguments.data_dir,
        }, sort_keys=True))
        print(f"::error::Snapshot directory {arguments.data_dir} does not exist.")
        return 1

    report = check_snapshot(arguments.data_dir, schemas, datasets, can_read=engine_read_probe)
    print(json.dumps({
        "ok": report.compatible,
        "artifact": arguments.artifact,
        "producer_sha": arguments.producer_sha,
        "engine_sha": arguments.engine_sha,
        **report.summary(),
    }, sort_keys=True))
    for item in report.migrated:
        print(f"::warning::{item.describe()}")
    if report.compatible:
        return 0
    print("::error::" + report.error_line(
        artifact=arguments.artifact, producer_sha=arguments.producer_sha,
        engine_sha=arguments.engine_sha,
    ))
    return 1


if __name__ == "__main__":
    sys.exit(main())
