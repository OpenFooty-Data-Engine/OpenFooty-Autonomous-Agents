"""Disposable Docker execution boundary for untrusted model-proposed patches.

The caller owns repository checkout and trusted policy selection. This module
passes only the checkout, proposal and test policy into a no-network container;
it never forwards host environment variables or GitHub/provider credentials.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from openfooty_agents.execution.sandbox import CheckResult, ExecutionResult, execute_patch_in_checkout
from openfooty_agents.providers.code_patch import parse_patch_proposal

_SHA = re.compile(r"^[0-9a-f]{40}$")
_MAX_INPUT_BYTES = 128_000


def build_docker_command(
    *, checkout: str | Path, proposal_file: str | Path, policy_file: str | Path,
    expected_base_sha: str, image: str, uid: int, gid: int,
) -> list[str]:
    """Build a hardened docker-run argv; never interpolate through a shell."""
    if not _SHA.fullmatch(expected_base_sha or ""):
        raise ValueError("A full expected base SHA is required")
    if not isinstance(image, str) or not image.strip():
        raise ValueError("A pinned execution image is required")
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in (uid, gid)):
        raise ValueError("Container user and group IDs must be non-negative integers")
    root = Path(checkout).resolve(strict=True)
    proposal = Path(proposal_file).resolve(strict=True)
    policy = Path(policy_file).resolve(strict=True)
    if not root.is_dir() or not proposal.is_file() or not policy.is_file():
        raise ValueError("Checkout, proposal and policy paths must exist")
    return [
        "docker", "run", "--rm",
        "--network", "none",
        "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m,mode=1777",
        "--mount", f"type=bind,source={root},target=/workspace",
        "--mount", f"type=bind,source={proposal},target=/input/proposal.json,readonly",
        "--mount", f"type=bind,source={policy},target=/input/policy.json,readonly",
        "--workdir", "/workspace",
        "--user", f"{uid}:{gid}",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "128",
        "--memory", "1g",
        "--cpus", "2",
        "--env", "HOME=/tmp",
        "--env", "PATH=/usr/local/bin:/usr/bin:/bin",
        image,
        "python", "-m", "openfooty_agents.execution.isolated_worker",
        "--execute",
        "--checkout", "/workspace",
        "--proposal", "/input/proposal.json",
        "--policy", "/input/policy.json",
        "--expected-base-sha", expected_base_sha,
    ]


def _validate_policy(payload: object) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...], int]:
    if not isinstance(payload, dict) or set(payload) != {
        "allowed_paths", "trusted_test_commands", "command_timeout_seconds",
    }:
        raise ValueError("Execution policy schema is invalid")
    paths = payload["allowed_paths"]
    commands = payload["trusted_test_commands"]
    timeout = payload["command_timeout_seconds"]
    if (
        not isinstance(paths, list) or not paths
        or any(not isinstance(path, str) or not path for path in paths)
        or len(paths) != len(set(paths))
    ):
        raise ValueError("Execution policy paths are invalid")
    if (
        not isinstance(commands, list) or not commands
        or any(
            not isinstance(command, list) or not command
            or any(not isinstance(part, str) or not part for part in command)
            for command in commands
        )
    ):
        raise ValueError("Trusted test commands are invalid")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 900:
        raise ValueError("Execution command timeout is invalid")
    return tuple(paths), tuple(tuple(command) for command in commands), timeout


def run_isolated_patch(
    proposal, *, checkout: str | Path, expected_base_sha: str,
    allowed_paths, trusted_test_commands, image: str = "openfooty-agent-executor:latest",
    docker_executable: str = "docker", container_timeout_seconds: int = 1020,
) -> ExecutionResult:
    """Run patch application/tests in an ephemeral no-network Docker container.

    allowed_paths and trusted_test_commands must come from reviewed repository
    policy, never from the task issue or model response.
    """
    if not _SHA.fullmatch(expected_base_sha or ""):
        raise ValueError("A full expected base SHA is required")
    if not isinstance(container_timeout_seconds, int) or not 1 <= container_timeout_seconds <= 1200:
        raise ValueError("Container timeout must be between 1 and 1200 seconds")
    proposal_payload = {
        "summary": proposal.summary, "patch": proposal.patch, "tests": list(proposal.tests),
    }
    policy_payload = {
        "allowed_paths": list(allowed_paths),
        "trusted_test_commands": [list(command) for command in trusted_test_commands],
        "command_timeout_seconds": min(900, container_timeout_seconds - 1),
    }
    # Validate before creating files or starting a container.
    _validate_policy(policy_payload)
    if len(json.dumps(proposal_payload).encode("utf-8")) > _MAX_INPUT_BYTES:
        raise ValueError("Patch proposal exceeds the isolated worker input limit")
    with tempfile.TemporaryDirectory(prefix="openfooty-isolated-input-") as temp:
        root = Path(temp)
        # Never mount the publisher's checkout into an untrusted test container.
        # The container gets a disposable copy, including its own isolated .git.
        isolated_checkout = root / "checkout"
        shutil.copytree(Path(checkout).resolve(strict=True), isolated_checkout, symlinks=True)
        proposal_file = root / "proposal.json"
        policy_file = root / "policy.json"
        proposal_file.write_text(json.dumps(proposal_payload), encoding="utf-8")
        policy_file.write_text(json.dumps(policy_payload), encoding="utf-8")
        proposal_file.chmod(0o444)
        policy_file.chmod(0o444)
        uid = os.getuid() if hasattr(os, "getuid") else 65532
        gid = os.getgid() if hasattr(os, "getgid") else 65532
        command = build_docker_command(
            checkout=isolated_checkout, proposal_file=proposal_file, policy_file=policy_file,
            expected_base_sha=expected_base_sha, image=image, uid=uid, gid=gid,
        )
        command[0] = docker_executable
        # Do not forward provider/GitHub secrets or the caller's ambient environment.
        host_env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", temp)}
        try:
            completed = subprocess.run(
                command, shell=False, check=False, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=container_timeout_seconds,
                env=host_env,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("Isolated worker exceeded its wall-clock timeout") from None
        except OSError as exc:
            raise RuntimeError(f"Isolated worker could not start ({type(exc).__name__})") from None
        try:
            payload = json.loads(completed.stdout)
        except (json.JSONDecodeError, TypeError):
            raise RuntimeError("Isolated worker returned no valid execution attestation") from None
        if not isinstance(payload, dict) or set(payload) != {
            "success", "changed_paths", "checks", "failure", "base_sha",
            "patch_sha256", "result_tree_sha",
        }:
            raise RuntimeError("Isolated worker returned a malformed execution attestation")
        if completed.returncode not in (0, 1):
            raise RuntimeError("Isolated worker exited unexpectedly")
        checks = tuple(CheckResult(
            tuple(item["command"]), item["returncode"], item["output"],
        ) for item in payload["checks"])
        result = ExecutionResult(
            success=payload["success"], changed_paths=tuple(payload["changed_paths"]),
            checks=checks, failure=payload["failure"], base_sha=payload["base_sha"],
            patch_sha256=payload["patch_sha256"], result_tree_sha=payload["result_tree_sha"],
        )
        if result.success != (completed.returncode == 0):
            raise RuntimeError("Isolated worker exit code did not match its attestation")
        if not result.success:
            return result

        _apply_and_verify_host_patch(
            checkout=checkout,
            patch=proposal.patch,
            expected_base_sha=expected_base_sha,
            result=result,
        )
        return result



def _apply_and_verify_host_patch(*, checkout, patch, expected_base_sha, result) -> None:
    """Apply a container-tested patch only after independent host-side tree verification."""
    host_root = Path(checkout).resolve(strict=True)
    host_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", str(host_root)),
        "LANG": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    status = subprocess.run(
        ("git", "status", "--porcelain", "--untracked-files=all"),
        cwd=str(host_root), env=host_env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=20, check=False,
    )
    base = subprocess.run(
        ("git", "rev-parse", "HEAD"), cwd=str(host_root), env=host_env,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=20, check=False,
    )
    if (
        status.returncode or status.stdout.strip() or base.returncode
        or base.stdout.strip() != expected_base_sha
        or result.base_sha != expected_base_sha
    ):
        raise RuntimeError("Pristine host checkout failed independent base verification")
    patch_check = subprocess.run(
        ("git", "apply", "--check", "--index", "--whitespace=error", "-"),
        cwd=str(host_root), env=host_env, input=patch,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=30, check=False,
    )
    if patch_check.returncode:
        raise RuntimeError("Host-side patch verification failed")
    applied = subprocess.run(
        ("git", "apply", "--index", "--whitespace=error", "-"),
        cwd=str(host_root), env=host_env, input=patch,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=30, check=False,
    )
    if applied.returncode:
        raise RuntimeError("Host-side patch application failed")
    try:
        host_changed = subprocess.run(
            ("git", "diff", "--cached", "--name-only", "-z"),
            cwd=str(host_root), env=host_env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=20, check=False,
        )
        host_tree = subprocess.run(
            ("git", "write-tree"), cwd=str(host_root), env=host_env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, check=False,
        )
        expected_paths = tuple(sorted(set(result.changed_paths)))
        actual_paths = tuple(sorted(item for item in host_changed.stdout.split("\x00") if item))
        patch_digest = hashlib.sha256(patch.encode("utf-8")).hexdigest()
        if (
            host_changed.returncode or host_tree.returncode
            or actual_paths != expected_paths
            or host_tree.stdout.strip() != result.result_tree_sha
            or patch_digest != result.patch_sha256
        ):
            raise RuntimeError("Container attestation did not match independently verified host patch tree")
    except Exception:
        subprocess.run(
            ("git", "reset", "--hard", expected_base_sha), cwd=str(host_root),
            env=host_env, capture_output=True, text=True, timeout=20, check=False,
        )
        subprocess.run(
            ("git", "clean", "-fd"), cwd=str(host_root), env=host_env,
            capture_output=True, text=True, timeout=20, check=False,
        )
        raise


def _execute_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Execute a patch inside the isolated worker container")
    parser.add_argument("--execute", action="store_true", required=True)
    parser.add_argument("--checkout", required=True)
    parser.add_argument("--proposal", required=True)
    parser.add_argument("--policy", required=True)
    parser.add_argument("--expected-base-sha", required=True)
    args = parser.parse_args(argv)
    try:
        proposal_path, policy_path = Path(args.proposal), Path(args.policy)
        if proposal_path.stat().st_size > _MAX_INPUT_BYTES or policy_path.stat().st_size > 16_384:
            raise ValueError("Worker input exceeds size limits")
        proposal = parse_patch_proposal(
            proposal_path.read_text(encoding="utf-8"),
            _validate_policy(json.loads(policy_path.read_text(encoding="utf-8")))[0],
        )
        paths, commands, timeout = _validate_policy(json.loads(policy_path.read_text(encoding="utf-8")))
        result = execute_patch_in_checkout(
            proposal, checkout=args.checkout, expected_base_sha=args.expected_base_sha,
            allowed_paths=paths, trusted_test_commands=commands,
            command_timeout_seconds=timeout,
        )
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError):
        print(json.dumps({
            "success": False, "changed_paths": [], "checks": [],
            "failure": "Worker input or execution policy was invalid",
            "base_sha": "", "patch_sha256": "", "result_tree_sha": "",
        }, sort_keys=True))
        return 1
    print(json.dumps(asdict(result), sort_keys=True))
    return 0 if result.success else 1


if __name__ == "__main__":
    raise SystemExit(_execute_cli())
