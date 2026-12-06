"""Command-line task intake using the private GitHub Contents ledger."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from openfooty_agents.coordinator.intake import enqueue_task, parse_task_definition
from openfooty_agents.integrations.github_ledger import (
    GitHubContentsLedgerStore,
    LedgerStoreError,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate and enqueue an OpenFooty agent task")
    parser.add_argument("task_file", help="Path to a strict JSON task definition")
    parser.add_argument("--max-items-per-task", type=int, default=2)
    args = parser.parse_args(argv)

    path = Path(args.task_file)
    try:
        if not path.is_file() or path.stat().st_size > 65_536:
            raise ValueError("Task file is missing or exceeds the 64 KiB limit")
        task = parse_task_definition(path.read_text(encoding="utf-8"))
        store = GitHubContentsLedgerStore()
        result = enqueue_task(
            store, task, max_items_per_task=args.max_items_per_task,
        )
    except ValueError:
        print(json.dumps({"ok": False, "error": "invalid_task_or_configuration"}))
        return 2
    except (OSError, UnicodeDecodeError):
        print(json.dumps({"ok": False, "error": "task_file_unavailable"}))
        return 2
    except LedgerStoreError:
        print(json.dumps({"ok": False, "error": "ledger_unavailable"}))
        return 3

    print(json.dumps({
        "ok": True,
        "created": result.created,
        "task_ids": list(result.task_ids),
        "split_count": result.split_count,
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
