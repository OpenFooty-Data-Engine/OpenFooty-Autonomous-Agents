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
import stat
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
    env = {"HOME": home, "PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "GIT_OPTIONAL_LOCKS": "0", "PYTEST_ADDOPTS": "-p no:cacheprovider"}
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


def _validate_patch_targets(checkout: Path, patch: str) -> None:
    """Reject symlinked patch targets before the trusted host applies a diff."""
    targets = []
    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            targets.append(line[6:])
        elif line == "+++ /dev/null":
            raise ValueError("Patch deletions are not supported")
    if not targets:
        raise ValueError("Patch does not declare supported file targets")
    root = checkout.resolve(strict=True)
    for relative in sorted(set(targets)):
        if not relative or relative.startswith("/") or "\\" in relative:
            raise ValueError("Patch target path is invalid")
        current = root
        for part in relative.split("/"):
            if part in ("", ".", ".."):
                raise ValueError("Patch target path is invalid")
            current = current / part
            if current.is_symlink():
                raise ValueError("Patch target traverses a symbolic link")
        try:
            current.resolve(strict=False).relative_to(root)
        except (OSError, RuntimeError, ValueError):
            raise ValueError("Patch target escapes the repository checkout") from None


def prepare_patch_in_checkout(
    proposal: CodePatchProposal,
    *,
    checkout: str | Path,
    expected_base_sha: str,
    allowed_paths: Sequence[str],
) -> ExecutionResult:
    """Apply a validated patch on the trusted host before the read-only test run."""
    if not isinstance(expected_base_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", expected_base_sha):
        raise ValueError("A full reconnaissance base commit SHA is required")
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
    try:
        _validate_patch_targets(root, proposal.patch)
    except ValueError:
        return ExecutionResult(False, (), (), "Patch target contains a symbolic link or escapes the checkout")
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
        unstaged = _run(("git", "diff", "--quiet"), cwd=root, timeout=20, env=env)
        tree = _run(("git", "write-tree"), cwd=root, timeout=20, env=env)
        if unstaged.returncode or tree.returncode or not re.fullmatch(r"[0-9a-f]{40}", tree.stdout.strip()):
            return ExecutionResult(False, changed, (), "Could not freeze the prepared patch tree")
        prepared = ExecutionResult(
            True, changed, (), "", base.stdout.strip(), patch_sha256, tree.stdout.strip(),
        )
        if not verify_prepared_checkout(root, prepared):
            return ExecutionResult(False, changed, (), "Host-prepared patch tree failed independent verification")
        return prepared


def verify_prepared_checkout(checkout: str | Path, prepared: ExecutionResult, *, verify_tree: bool = True) -> bool:
    """Verify the staged tree and changed-file bytes against the host preparation."""
    if not prepared.success or not prepared.base_sha or not prepared.result_tree_sha:
        return False
    try:
        root = Path(checkout).resolve(strict=True)
        with tempfile.TemporaryDirectory(prefix="openfooty-agent-verify-home-") as home:
            env = _safe_environment(home)
            base = _run(("git", "rev-parse", "HEAD"), cwd=root, timeout=20, env=env)
            tree = _run(("git", "write-tree"), cwd=root, timeout=20, env=env) if verify_tree else None
            changed = _changed_paths(root, env)
            unstaged = _run(("git", "diff", "--quiet"), cwd=root, timeout=20, env=env)
            if (
                base.returncode or (verify_tree and (tree is None or tree.returncode))
                or unstaged.returncode
                or base.stdout.strip() != prepared.base_sha
                or (verify_tree and tree is not None and tree.stdout.strip() != prepared.result_tree_sha)
                or changed != prepared.changed_paths
            ):
                return False
            for relative in prepared.changed_paths:
                path = root
                for part in relative.split("/"):
                    path = path / part
                    if path.is_symlink():
                        return False
                # Read each changed file through one no-follow file descriptor.
                # fstat before/after prevents a path swap or in-place write race
                # between mode validation and blob hashing.
                descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                try:
                    before = os.fstat(descriptor)
                    if not stat.S_ISREG(before.st_mode) or before.st_size > 256_000:
                        return False
                    actual_mode = "100755" if before.st_mode & 0o111 else "100644"
                    digest = hashlib.sha1(f"blob {before.st_size}\0".encode("ascii"))
                    bytes_read = 0
                    while True:
                        chunk = os.read(descriptor, 64 * 1024)
                        if not chunk:
                            break
                        bytes_read += len(chunk)
                        digest.update(chunk)
                    after = os.fstat(descriptor)
                    if (
                        bytes_read != before.st_size
                        or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_mode)
                        != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_mode)
                    ):
                        return False
                finally:
                    os.close(descriptor)
                entry = _run(("git", "ls-files", "--stage", "--", relative), cwd=root, timeout=20, env=env)
                parts = entry.stdout.strip().split(maxsplit=2)
                if entry.returncode or len(parts) != 3 or not parts[2].startswith("0\t"):
                    return False
                mode, blob_sha = parts[0], parts[1]
                if mode != actual_mode or digest.hexdigest() != blob_sha:
                    return False
            if verify_tree:
                tree_after = _run(("git", "write-tree"), cwd=root, timeout=20, env=env)
                if tree_after.returncode or tree_after.stdout.strip() != prepared.result_tree_sha:
                    return False
            return True
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return False


def run_trusted_tests_on_prepared_checkout(
    checkout: str | Path,
    *,
    expected_base_sha: str,
    expected_tree_sha: str,
    expected_patch_sha256: str,
    expected_changed_paths: Sequence[str],
    trusted_test_commands: Sequence[Sequence[str]],
    command_timeout_seconds: int = 300,
    verify_tree: bool = True,
) -> ExecutionResult:
    """Run policy-owned tests against a host-prepared, read-only checkout."""
    if isinstance(command_timeout_seconds, bool) or not isinstance(command_timeout_seconds, int) or not 1 <= command_timeout_seconds <= 900:
        raise ValueError("Command timeout must be between 1 and 900 seconds")
    if not re.fullmatch(r"[0-9a-f]{40}", expected_base_sha or ""):
        raise ValueError("A full expected base SHA is required")
    if not re.fullmatch(r"[0-9a-f]{40}", expected_tree_sha or ""):
        raise ValueError("A full expected prepared tree SHA is required")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_patch_sha256 or ""):
        raise ValueError("A full expected patch digest is required")
    changed = tuple(sorted(set(expected_changed_paths)))
    if not changed or changed != tuple(expected_changed_paths):
        raise ValueError("Expected changed paths must be a non-empty sorted unique list")
    prepared = ExecutionResult(
        True, changed, (), "", expected_base_sha, expected_patch_sha256, expected_tree_sha,
    )
    def outcome(success: bool, checks: Sequence[CheckResult], failure: str = "") -> ExecutionResult:
        return ExecutionResult(
            success, changed, tuple(checks), failure,
            expected_base_sha, expected_patch_sha256, expected_tree_sha,
        )
    root = Path(checkout).resolve(strict=True)
    if not verify_prepared_checkout(root, prepared, verify_tree=verify_tree):
        return outcome(False, (), "Read-only worker checkout did not match the host-prepared tree")
    checks: list[CheckResult] = []
    with tempfile.TemporaryDirectory(prefix="openfooty-agent-test-home-") as home:
        env = _safe_environment(home)
        for command in trusted_test_commands:
            argv = tuple(command)
            if not argv or Path(argv[0]).name not in _ALLOWED_TEST_EXECUTABLES:
                return outcome(False, checks, "Test command is not in the trusted executable allowlist")
            try:
                result = _run(argv, cwd=root, timeout=command_timeout_seconds, env=env)
            except subprocess.TimeoutExpired:
                return outcome(False, checks, "Trusted test command timed out")
            checks.append(CheckResult(argv, result.returncode, result.stdout[-_MAX_OUTPUT:]))
            if result.returncode:
                return outcome(False, checks, "A trusted test command failed")
        if not checks:
            return outcome(False, (), "At least one trusted test command is required")
    if not verify_prepared_checkout(root, prepared, verify_tree=verify_tree):
        return outcome(False, checks, "Tests modified the prepared checkout")
    return ExecutionResult(
        True, changed, tuple(checks), "", expected_base_sha,
        expected_patch_sha256, expected_tree_sha,
    )


def execute_patch_in_checkout(
    proposal: CodePatchProposal,
    *,
    checkout: str | Path,
    expected_base_sha: str,
    allowed_paths: Sequence[str],
    trusted_test_commands: Sequence[Sequence[str]],
    command_timeout_seconds: int = 300,
) -> ExecutionResult:
    """Apply a validated patch and run trusted checks in a prepared checkout."""
    prepared = prepare_patch_in_checkout(
        proposal, checkout=checkout, expected_base_sha=expected_base_sha,
        allowed_paths=allowed_paths,
    )
    if not prepared.success:
        return prepared
    return run_trusted_tests_on_prepared_checkout(
        checkout, expected_base_sha=prepared.base_sha,
        expected_tree_sha=prepared.result_tree_sha,
        expected_patch_sha256=prepared.patch_sha256,
        expected_changed_paths=prepared.changed_paths,
        trusted_test_commands=trusted_test_commands,
        command_timeout_seconds=command_timeout_seconds,
    )
