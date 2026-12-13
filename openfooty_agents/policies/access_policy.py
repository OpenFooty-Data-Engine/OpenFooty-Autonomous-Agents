"""Configurable fail-closed file/path policy extracted from both projects."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Iterable


MAX_TARGETS = 15
MAX_FILE_CHARS = 50_000
MAX_TOTAL_CHARS = 200_000

EXTENSIONS = frozenset({
    ".py", ".md", ".json", ".toml", ".yaml", ".yml",
    ".ini", ".cfg", ".txt", ".sql",
})
PROTECTED_WORKFLOWS = frozenset({
    ".github/workflows/cloud-ai-agent-pr-only.yml",
    ".github/workflows/cloud-agent-owner-signoff.yml",
})
BLOCKED_PARTS = frozenset({
    ".git", ".circleci", ".venv", "venv", "node_modules",
    "migrations", "migration", "data", "datasets", "reports",
    "diagnostics", "artifacts", "secrets", "credentials",
})
BLOCKED_FILENAMES = frozenset({
    "pyproject.toml", "setup.py", "setup.cfg", "poetry.lock", "uv.lock",
    "pipfile", "pipfile.lock", "environment.yml", "environment.yaml",
    "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    "cargo.toml", "gemfile", "gemfile.lock", "go.mod", "go.sum",
})
SENSITIVE_NAME_PARTS = (
    ".env", "secret", "credential", "token", "private_key", "id_rsa",
)


@dataclass(frozen=True)
class RepositoryAccessProfile:
    key: str
    repository: str
    owner_signoff_paths: frozenset[str]
    allowed_cloud_agent_paths: frozenset[str]
    owner_signoff_prefixes: tuple[str, ...] = ()
    allowed_paths: frozenset[str] | None = None


APP_PROFILE = RepositoryAccessProfile(
    key="app",
    repository="OpenFooty-Data-Engine/football-prediction-app",
    owner_signoff_paths=frozenset({
        "scripts/cloud_agent/patch_agent.py",
        "scripts/cloud_agent/access_policy.py",
        "scripts/cloud_agent/role_contract.py",
        "scripts/cloud_agent/auto_merge_pr.py",
        "scripts/cloud_agent/poll_owner_commands.py",
        "scripts/agent_roles/pr_review.py",
        "scripts/agent_roles/merge_eligible_pr.py",
        "scripts/retry_quota_detection.py",
        "scripts/fetch_agent_retry_context.py",
        "scripts/retry_run_logs.py",
    }),
    allowed_cloud_agent_paths=frozenset({
        "scripts/cloud_agent/patch_agent.py",
        "scripts/cloud_agent/role_contract.py",
        "scripts/cloud_agent/auto_merge_pr.py",
    }),
    owner_signoff_prefixes=("docs/verification/",),
)

SANDBOX_PROFILE = RepositoryAccessProfile(
    key="sandbox",
    repository="OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox",
    owner_signoff_paths=frozenset(),
    allowed_cloud_agent_paths=frozenset(),
    allowed_paths=frozenset({"tests/test_agent_sandbox.py"}),
)

ENGINE_PROFILE = RepositoryAccessProfile(
    key="engine",
    repository="OpenFooty-Data-Engine/OpenFooty-Data-Engine",
    owner_signoff_paths=frozenset({
        "scripts/cloud_agent/patch_agent.py",
        "scripts/cloud_agent/access_policy.py",
        "scripts/cloud_agent/role_contract.py",
    }),
    allowed_cloud_agent_paths=frozenset({
        "scripts/cloud_agent/patch_agent.py",
        "scripts/cloud_agent/role_contract.py",
    }),
)

ACTIONS_PROFILE = RepositoryAccessProfile(
    key="actions",
    repository="OpenFooty-Data-Engine/OpenFooty-Agent-Actions",
    owner_signoff_paths=frozenset(),
    allowed_cloud_agent_paths=frozenset(),
    allowed_paths=frozenset({"tests/test_actions.py"}),
)


def is_workflow_target(path: str) -> bool:
    return (
        isinstance(path, str)
        and path.startswith(".github/workflows/")
        and path.lower().endswith((".yml", ".yaml"))
    )


def requires_owner_signoff(paths: Iterable[str], profile: RepositoryAccessProfile) -> bool:
    return any(
        is_workflow_target(path)
        or path in profile.owner_signoff_paths
        or any(path.startswith(prefix) for prefix in profile.owner_signoff_prefixes)
        for path in paths
    )


def safe_relative(path: str, profile: RepositoryAccessProfile) -> bool:
    if (
        not isinstance(path, str) or not path or len(path) > 240
        or path.startswith(("/", "\\")) or "\\" in path
    ):
        return False
    if profile.allowed_paths is not None and path not in profile.allowed_paths:
        return False
    parts = [part.lower() for part in path.split("/")]
    if any(part in {"", ".", ".."} for part in parts):
        return False
    if ".github" in parts:
        if len(parts) != 3 or parts[1] != "workflows" or not is_workflow_target(path):
            return False
        if path.lower() in PROTECTED_WORKFLOWS or parts[-1].startswith(
            ("cloud-ai-agent-", "cloud-agent-owner-signoff")
        ):
            return False
    elif any(part in BLOCKED_PARTS for part in parts):
        return False
    if (
        path.lower().startswith("scripts/cloud_agent/")
        and path.lower() not in profile.allowed_cloud_agent_paths
    ):
        return False
    name = parts[-1]
    if any(token in name for token in SENSITIVE_NAME_PARTS):
        return False
    if name.startswith("requirements") and name.endswith(".txt"):
        return False
    if name in BLOCKED_FILENAMES:
        return False
    if name.endswith((".pem", ".key", ".p12", ".pfx", ".sqlite", ".db", ".parquet", ".csv")):
        return False
    suffix = "." + name.rsplit(".", 1)[-1] if "." in name else ""
    return suffix in EXTENSIONS



def resolve_scoped_path(root: str | Path, path: str, profile: RepositoryAccessProfile) -> Path:
    """Resolve a policy-approved path without following symlinks or escaping root."""
    if not safe_relative(path, profile):
        raise ValueError("Path is outside the repository access policy")
    base = Path(root).resolve(strict=True)
    if not base.is_dir():
        raise ValueError("Repository checkout root must be a directory")
    candidate = base
    for part in path.split("/"):
        candidate = candidate / part
        if candidate.is_symlink():
            raise ValueError("Symbolic links are not accepted in scoped source paths")
    try:
        resolved = candidate.resolve(strict=False)
        resolved.relative_to(base)
    except (OSError, RuntimeError, ValueError):
        raise ValueError("Scoped source path escapes the repository checkout") from None
    return candidate

def safe_target(mode: str, path: str, profile: RepositoryAccessProfile) -> bool:
    if mode == "project":
        return safe_relative(path, profile)
    if mode != "test_only":
        return False
    low = path.lower()
    denied = (
        ".github/", "scripts/cloud_agent/", "tvd.py", "engine.py", "app.py",
        "requirements", "pyproject.toml", "setup.py", "lock", "secret",
        "credential", "migration", "database", "provider", "adapter",
        "collector", "collection", "prediction", "model", "scoring", "ledger",
        "workflow", "config/", "data/", "diagnostics/", "reports/",
    )
    return (
        safe_relative(path, profile)
        and not any(token in low for token in denied)
        and path.endswith(".py")
        and (
            path.startswith("tests/")
            or re.fullmatch(r"test_[A-Za-z0-9_]+\.py", path) is not None
        )
    )


def parse_targets(raw: str, mode: str, profile: RepositoryAccessProfile) -> list[str]:
    if not isinstance(raw, str):
        raise ValueError("Target list must be text")
    targets = [path.strip() for path in re.split(r"[,\n]+", raw) if path.strip()]
    limit = 5 if mode == "test_only" else MAX_TARGETS
    if not targets or len(targets) > limit:
        raise ValueError("Target count exceeds access-mode limit")
    if len(set(targets)) != len(targets) or not all(
        safe_target(mode, path, profile) for path in targets
    ):
        raise ValueError("One or more target paths are outside the selected access policy")
    return targets
