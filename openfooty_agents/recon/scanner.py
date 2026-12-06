"""Safe, read-only repository reconnaissance before an agent claims work.

The scanner inventories structure and reads only bounded, non-secret project
instructions and manifests. It never executes repository code or reads secret
file contents. Its report is intended to be attached to the task handoff.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
from typing import Any
from urllib.parse import urlsplit

EXCLUDED_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "dist", "build",
    ".next", ".nuxt", ".streamlit/secrets",
}
SECRET_PARTS = {
    ".env", "secrets", "secret", "credentials", "credential", "private",
    "id_rsa", "id_ed25519", "token", "password", "passwd",
}
SAFE_CONTEXT_NAMES = {
    "README.md", "AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md",
    "pyproject.toml", "setup.cfg", "tox.ini", "pytest.ini",
    "package.json", "Cargo.toml", "go.mod", "Makefile",
    "requirements.txt", "Pipfile", "poetry.lock",
}
MAX_FILES = 12000
MAX_FILE_BYTES = 256_000
MAX_CONTEXT_CHARS = 5000


def _is_secret_path(relative: str) -> bool:
    parts = [part.lower() for part in Path(relative).parts]
    return any(
        part in SECRET_PARTS
        or part.startswith(".env")
        or any(marker in part for marker in ("secret", "credential", "private_key"))
        for part in parts
    )


def _git(root: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            check=False, capture_output=True, text=True, timeout=4,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _category(path: str) -> str:
    lower = path.lower()
    name = Path(lower).name
    if lower.startswith((".github/workflows/", ".github/actions/")):
        return "automation"
    if name in {"readme.md", "agents.md", "claude.md", "contributing.md"} or lower.startswith(("docs/", "documentation/")):
        return "documentation"
    if any(part in lower.split("/") for part in ("test", "tests", "spec", "specs")) or name.startswith(("test_", "spec_")):
        return "tests"
    if name in SAFE_CONTEXT_NAMES or name.endswith((".toml", ".ini", ".cfg", ".yaml", ".yml")):
        return "configuration"
    if lower.startswith(("src/", "app/", "lib/", "openfooty_agents/")):
        return "source"
    if any(part in lower.split("/") for part in ("data", "datasets", "fixtures", "assets")):
        return "data_or_assets"
    return "other"




def _origin_repository(root: Path) -> str:
    """Return owner/repo for a GitHub origin without retaining URL credentials."""
    remote = _git(root, "remote", "get-url", "origin")
    if not remote:
        return ""
    if remote.startswith("git@github.com:"):
        path = remote.split(":", 1)[1]
        host = "github.com"
    else:
        parsed = urlsplit(remote)
        host = (parsed.hostname or "").lower()
        path = parsed.path.lstrip("/")
    if host != "github.com":
        return ""
    path = path.removesuffix(".git").strip("/")
    parts = path.split("/")
    if len(parts) != 2 or any(
        not part or part in {".", ".."} or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-" for ch in part)
        for part in parts
    ):
        return ""
    return "/".join(parts)

def scan_repository(root: str | Path) -> dict[str, Any]:
    """Return a bounded, secret-safe structural report without executing code."""
    base = Path(root).resolve()
    if not base.is_dir():
        raise ValueError("Repository root must be an existing directory")

    inventory: list[dict[str, str]] = []
    categories: dict[str, int] = {}
    context: dict[str, str] = {}
    skipped_secret_count = 0
    truncated = False

    for current, dirs, files in os.walk(base):
        current_path = Path(current)
        relative_dir = current_path.relative_to(base).as_posix()
        dirs[:] = sorted(
            name for name in dirs
            if name not in EXCLUDED_DIRS
            and not _is_secret_path((relative_dir + "/" + name).lstrip("./"))
        )
        for filename in sorted(files):
            absolute = current_path / filename
            relative = absolute.relative_to(base).as_posix()
            if _is_secret_path(relative):
                skipped_secret_count += 1
                continue
            try:
                if absolute.is_symlink():
                    continue
                if len(inventory) >= MAX_FILES:
                    truncated = True
                    break
                inventory.append({"path": relative, "category": _category(relative)})
                categories[_category(relative)] = categories.get(_category(relative), 0) + 1
                if filename in SAFE_CONTEXT_NAMES:
                    try:
                        if absolute.stat().st_size <= MAX_FILE_BYTES:
                            raw = absolute.read_bytes()
                            if b"\\x00" not in raw:
                                context[relative] = raw.decode("utf-8", errors="replace")[:MAX_CONTEXT_CHARS]
                    except OSError:
                        pass
            except OSError:
                continue
        if truncated:
            break

    top_level = sorted({
        item["path"].split("/", 1)[0]
        for item in inventory
    })
    workflows = [item["path"] for item in inventory if item["path"].startswith(".github/workflows/")]
    agent_instructions = [
        path for path in context
        if Path(path).name in {"AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md"}
    ]
    test_paths = [item["path"] for item in inventory if item["category"] == "tests"]
    manifests = [
        item["path"] for item in inventory
        if Path(item["path"]).name in SAFE_CONTEXT_NAMES
        or Path(item["path"]).name.endswith((".toml", ".lock"))
    ]
    report: dict[str, Any] = {
        "schema_version": 1,
        "repository_root_name": base.name,
        "repository": _origin_repository(base),
        "git": {
            "head_sha": _git(base, "rev-parse", "HEAD"),
            "branch": _git(base, "branch", "--show-current"),
            "working_tree_status": _git(base, "status", "--short")[:4000],
            "recent_commits": _git(base, "log", "-5", "--oneline")[:2000].splitlines(),
        },
        "inventory": inventory,
        "inventory_truncated": truncated,
        "skipped_secret_path_count": skipped_secret_count,
        "top_level_entries": top_level,
        "category_counts": dict(sorted(categories.items())),
        "workflow_files": workflows,
        "test_paths": test_paths[:500],
        "manifest_and_config_files": manifests[:500],
        "agent_instruction_files": agent_instructions,
        "safe_project_context": context,
        "scan_policy": {
            "read_only": True,
            "repository_code_executed": False,
            "secret_file_contents_read": False,
            "excluded_directories": sorted(EXCLUDED_DIRS),
        },
    }
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    report["scan_id"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a safe repository reconnaissance report")
    parser.add_argument("repository", nargs="?", default=".")
    parser.add_argument("--output", default="repository-reconnaissance.json")
    args = parser.parse_args()
    report = scan_repository(args.repository)
    destination = Path(args.output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({
        "scan_id": report["scan_id"],
        "repository_root_name": report["repository_root_name"],
        "files_inventoried": len(report["inventory"]),
        "inventory_truncated": report["inventory_truncated"],
        "workflow_count": len(report["workflow_files"]),
        "test_path_count": len(report["test_paths"]),
        "agent_instruction_files": report["agent_instruction_files"],
        "report_path": str(destination),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
