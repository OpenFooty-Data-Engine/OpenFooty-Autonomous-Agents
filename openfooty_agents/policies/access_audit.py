"""Print the effective repository permissions and the entry that granted them.

    python -m openfooty_agents.policies.access_audit
    python -m openfooty_agents.policies.access_audit --repository owner/name
    python -m openfooty_agents.policies.access_audit --json

The answer for a repository is the first matching entry in
config/repositories.json. Reading it here is the only way to tell a grant that
came from a wildcard apart from one that lists the repository by name.
"""
from __future__ import annotations

import argparse
import json
import sys

from openfooty_agents.policies.repository_registry import (
    RepositoryRegistry,
    RepositoryRegistryError,
    load_registry,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="access_audit", description=__doc__)
    parser.add_argument(
        "--registry", default=None,
        help="path to the registry (default: config/repositories.json)",
    )
    parser.add_argument(
        "--repository", action="append", default=None, metavar="OWNER/NAME",
        help="also report the effective access for this repository; repeatable",
    )
    parser.add_argument("--json", action="store_true", help="emit one JSON object per run")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        registry: RepositoryRegistry = load_registry(arguments.registry)
    except RepositoryRegistryError as exc:
        print(json.dumps({"ok": False, "error": "repository_registry_unreadable", "detail": str(exc)}))
        return 2
    rows = registry.audit_rows(arguments.repository or ())
    if arguments.json:
        print(json.dumps({
            "ok": True,
            "registry": registry.path,
            "version": registry.version,
            "rows": rows,
        }, sort_keys=True))
        return 0
    print(f"{registry.path} ({registry.version})")
    headers = ("pattern", "access", "source", "reason")
    print("  " + " | ".join(headers))
    for row in rows:
        print("  " + " | ".join(row.get(header, "") for header in headers))
    return 0


if __name__ == "__main__":
    sys.exit(main())
