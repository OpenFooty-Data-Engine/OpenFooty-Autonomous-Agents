"""Apply validated patches and run trusted checks inside a pre-isolated checkout.

The caller must provision a disposable, network-restricted runner and a clean
checkout. This module is a guardrail inside that boundary, not a sandbox
implementation and not a PR publisher.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
import re
from pathlib import Path
import subprocess
import tempfile
from typing import Sequence

from openfooty_agents.providers.code_patch import CodePatchProposal, PatchProposalError, parse_patch_proposal

_MAX_OUTPUT = 20_000
_ALLOWED_TEST_EXECUTABLES = {"python", "python3", "pytest"}


@dataclass(frozen=True)
class CheckResult:
    command: tuple[str, ...]
    returncode: int
    output: str


@dataclass(frozen=True)
class ExecutionResult:
    success: bool
    changed_paths: tuple[str, ...]
    checks: tuple[CheckResult, ...]
    failure: str = ""
    base_sha: str = ""
    patch_sha256: str = ""
    result_tree_sha: str = ""


def _run(argv: Sequence[str], *, cwd: Path, timeout: int, env: dict[str, str]) -> subprocess.CompletedProcess:
    if not argv or any(not isinstance(part, str) or not part for part in argv):
        raise ValueError("Commands must be non-empty argument arrays")
    return subprocess.run(
        list(argv), cwd=str(cwd), env=env, shell=False, check=False,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


def _safe_environment(home: str) -> dict[str, str]:
    env = {"HOME": home, "PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
    for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _changed_paths(root: Path, env: dict[str, str]) -> tuple[str, ...]:
    staged = _run(("git", "diff", "--cached", "--name-only", "-z"), cwd=root, timeout=20, env=env)
    unstaged = _run(("git", "diff", "--name-only", "-z"), cwd=root, timeout=20, env=env)
    untracked = _run(("git", "ls-files", "--others", "--exclude-standard", "-z"), cwd=root, timeout=20, env=env)
    if staged.returncode or unstaged.returncode or untracked.returncode:
        raise RuntimeError("Could not verify changed paths")
    return tuple(sorted(set(
        item for output in (staged.stdout, unstaged.stdout, untracked.stdout)
        for item in output.split("\x00") if item
    )))


def execute_patch_in_checkout(
    proposal: CodePatchProposal,
    *,
    checkout: str | Path,
    expected_base_sha: str,
    allowed_paths: Sequence[str],
    trusted_test_commands: Sequence[Sequence[str]],
    command_timeout_seconds: int = 300,
) -> ExecutionResult:
    """Apply a validated diff and run caller-supplied trusted test argv arrays.

    The checkout must already be disposable and isolated by its caller. Test
    commands come from trusted repository policy, never from model output.
    No credentials, git push, PR creation, or task settlement occurs here.
    """
    if command_timeout_seconds < 1 or command_timeout_seconds > 900:
        raise ValueError("Command timeout must be between 1 and 900 seconds")
    if not isinstance(expected_base_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", expected_base_sha):
        raise ValueError("A full reconnaissance base commit SHA is required")
    # Re-parse at the execution boundary; do not trust a caller-created object.
    proposal = parse_patch_proposal(
        __import__("json").dumps({
            "summary": proposal.summary, "patch": proposal.patch,
            "tests": list(proposal.tests),
        }),
        allowed_paths,
    )
    root = Path(checkout).resolve(strict=True)
    if not root.is_dir() or not (root / ".git").exists():
        raise ValueError("Execution requires an existing Git checkout")
    with tempfile.TemporaryDirectory(prefix="openfooty-agent-home-") as home:
        env = _safe_environment(home)
        status = _run(("git", "status", "--porcelain", "--untracked-files=all"), cwd=root, timeout=20, env=env)
        if status.returncode or status.stdout.strip():
            raise ValueError("Checkout must have a clean tracked working tree")
        base = _run(("git", "rev-parse", "HEAD"), cwd=root, timeout=20, env=env)
        if base.returncode or not re.fullmatch(r"[0-9a-f]{40}", base.stdout.strip()):
            raise ValueError("Checkout base commit could not be verified")
        if base.stdout.strip() != expected_base_sha:
            raise ValueError("Checkout commit changed since reconnaissance; rescan before execution")
        patch_sha256 = hashlib.sha256(proposal.patch.encode("utf-8")).hexdigest()
        patch_check = subprocess.run(
            ("git", "apply", "--check", "--index", "--whitespace=error", "-"), cwd=str(root), env=env,
            input=proposal.patch, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        if patch_check.returncode:
            return ExecutionResult(False, (), (), "Patch failed git apply --check")
        applied = subprocess.run(
            ("git", "apply", "--index", "--whitespace=error", "-"), cwd=str(root), env=env,
            input=proposal.patch, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        if applied.returncode:
            return ExecutionResult(False, (), (), "Patch could not be applied")
        changed = _changed_paths(root, env)
        if not changed:
            return ExecutionResult(False, (), (), "Patch applied no file changes")
        if set(changed) - set(allowed_paths):
            return ExecutionResult(False, changed, (), "Applied patch changed paths outside the task allowlist")
        # Freeze the exact staged tree that the trusted checks are about to test.
        tree_before_tests = _run(("git", "write-tree"), cwd=root, timeout=20, env=env)
        if tree_before_tests.returncode or not re.fullmatch(r"[0-9a-f]{40}", tree_before_tests.stdout.strip()):
            return ExecutionResult(False, changed, (), "Could not capture the pre-test Git tree")
        checks: list[CheckResult] = []
        for command in trusted_test_commands:
            argv = tuple(command)
            if not argv or Path(argv[0]).name not in _ALLOWED_TEST_EXECUTABLES:
                return ExecutionResult(False, changed, tuple(checks), "Test command is not in the trusted executable allowlist")
            try:
                result = _run(argv, cwd=root, timeout=command_timeout_seconds, env=env)
            except subprocess.TimeoutExpired:
                return ExecutionResult(False, changed, tuple(checks), "Trusted test command timed out")
            checks.append(CheckResult(argv, result.returncode, result.stdout[-_MAX_OUTPUT:]))
            if result.returncode:
                return ExecutionResult(False, changed, tuple(checks), "A trusted test command failed")
        if not checks:
            return ExecutionResult(False, changed, (), "At least one trusted test command is required")
        final_changed = _changed_paths(root, env)
        unstaged_check = _run(("git", "diff", "--quiet"), cwd=root, timeout=20, env=env)
        if final_changed != changed or unstaged_check.returncode:
            return ExecutionResult(False, final_changed, tuple(checks), "Tests modified the verified checkout")
        tree = _run(("git", "write-tree"), cwd=root, timeout=20, env=env)
        if tree.returncode or not re.fullmatch(r"[0-9a-f]{40}", tree.stdout.strip()):
            return ExecutionResult(False, changed, tuple(checks), "Could not verify tested Git tree")
        if tree.stdout.strip() != tree_before_tests.stdout.strip():
            return ExecutionResult(False, final_changed, tuple(checks), "Tests modified the staged Git tree")
        return ExecutionResult(
            True, changed, tuple(checks), "", base.stdout.strip(),
            patch_sha256, tree.stdout.strip(),
        )
