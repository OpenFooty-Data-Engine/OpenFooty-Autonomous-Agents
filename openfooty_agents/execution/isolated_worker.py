"""Disposable Docker test boundary for host-prepared model-proposed patches.

The caller owns repository checkout, patch application and trusted policy
selection. This module mounts the prepared checkout read-only into a no-network
container and forwards no proposal, host environment variables, or credentials.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from openfooty_agents.execution.sandbox import (
    CheckResult, ExecutionResult, prepare_patch_in_checkout,
    run_trusted_tests_on_prepared_checkout, verify_prepared_checkout,
)

_SHA = re.compile(r"^[0-9a-f]{40}$")
_MAX_INPUT_BYTES = 128_000


def build_docker_command(
    *, checkout: str | Path, policy_file: str | Path,
    expected_base_sha: str, image: str, uid: int, gid: int,
) -> list[str]:
    """Build a hardened, read-only docker-run argv; never interpolate through a shell."""
    if not _SHA.fullmatch(expected_base_sha or ""):
        raise ValueError("A full expected base SHA is required")
    if not isinstance(image, str) or not image.strip():
        raise ValueError("An execution image is required")
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in (uid, gid)):
        raise ValueError("Container user and group IDs must be non-negative integers")
    root = Path(checkout).resolve(strict=True)
    policy = Path(policy_file).resolve(strict=True)
    if not root.is_dir() or not policy.is_file():
        raise ValueError("Checkout and policy paths must exist")
    return [
        "docker", "run", "--rm",
        "--network", "none",
        "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m,mode=1777",
        "--mount", f"type=bind,source={root},target=/workspace,readonly",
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
        "--policy", "/input/policy.json",
        "--expected-base-sha", expected_base_sha,
    ]


def _validate_policy(payload: object) -> tuple[
    tuple[str, ...], tuple[tuple[str, ...], ...], int, str, str, tuple[str, ...],
]:
    if not isinstance(payload, dict) or set(payload) != {
        "allowed_paths", "trusted_test_commands", "command_timeout_seconds",
        "expected_tree_sha", "expected_patch_sha256", "expected_changed_paths",
    }:
        raise ValueError("Execution policy schema is invalid")
    paths = payload["allowed_paths"]
    commands = payload["trusted_test_commands"]
    timeout = payload["command_timeout_seconds"]
    tree_sha = payload["expected_tree_sha"]
    patch_sha = payload["expected_patch_sha256"]
    changed_paths = payload["expected_changed_paths"]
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
    if not isinstance(tree_sha, str) or not _SHA.fullmatch(tree_sha):
        raise ValueError("Expected prepared tree SHA is invalid")
    if not isinstance(patch_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", patch_sha):
        raise ValueError("Expected patch digest is invalid")
    if (
        not isinstance(changed_paths, list) or not changed_paths
        or any(not isinstance(path, str) or not path for path in changed_paths)
        or changed_paths != sorted(set(changed_paths))
        or set(changed_paths) - set(paths)
    ):
        raise ValueError("Expected changed paths are invalid")
    return (
        tuple(paths), tuple(tuple(command) for command in commands), timeout,
        tree_sha, patch_sha, tuple(changed_paths),
    )


def run_isolated_patch(
    proposal, *, checkout: str | Path, expected_base_sha: str,
    allowed_paths, trusted_test_commands, image: str = "openfooty-agent-executor:latest",
    docker_executable: str = "docker", container_timeout_seconds: int = 1020,
) -> ExecutionResult:
    """Prepare the patch on the host, then test it in a read-only no-network container.

    Only the host applies the model diff. The container receives a read-only
    checkout and policy-owned test commands; it receives no proposal, Git
    metadata write access, credentials, or provider configuration.
    """
    if not _SHA.fullmatch(expected_base_sha or ""):
        raise ValueError("A full expected base SHA is required")
    if isinstance(container_timeout_seconds, bool) or not isinstance(container_timeout_seconds, int) or not 1 <= container_timeout_seconds <= 1200:
        raise ValueError("Container timeout must be between 1 and 1200 seconds")
    proposal_payload = {
        "summary": proposal.summary, "patch": proposal.patch, "tests": list(proposal.tests),
    }
    if len(json.dumps(proposal_payload).encode("utf-8")) > _MAX_INPUT_BYTES:
        raise ValueError("Patch proposal exceeds the isolated worker input limit")
    prepared = prepare_patch_in_checkout(
        proposal, checkout=checkout, expected_base_sha=expected_base_sha,
        allowed_paths=allowed_paths,
    )
    if not prepared.success:
        return prepared
    policy_payload = {
        "allowed_paths": list(allowed_paths),
        "trusted_test_commands": [list(command) for command in trusted_test_commands],
        "command_timeout_seconds": min(900, container_timeout_seconds - 1),
        "expected_tree_sha": prepared.result_tree_sha,
        "expected_patch_sha256": prepared.patch_sha256,
        "expected_changed_paths": list(prepared.changed_paths),
    }
    _validate_policy(policy_payload)
    with tempfile.TemporaryDirectory(prefix="openfooty-isolated-input-") as temp:
        root = Path(temp)
        policy_file = root / "policy.json"
        policy_file.write_text(json.dumps(policy_payload), encoding="utf-8")
        policy_file.chmod(0o444)
        uid = os.getuid() if hasattr(os, "getuid") else 65532
        gid = os.getgid() if hasattr(os, "getgid") else 65532
        command = build_docker_command(
            checkout=checkout, policy_file=policy_file,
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
        if (
            result.base_sha != prepared.base_sha
            or result.patch_sha256 != prepared.patch_sha256
            or result.result_tree_sha != prepared.result_tree_sha
            or result.changed_paths != prepared.changed_paths
        ):
            raise RuntimeError("Isolated worker attestation did not match the host-prepared patch tree")
        if not verify_prepared_checkout(checkout, prepared):
            raise RuntimeError("Host checkout changed during read-only isolated testing")
        return ExecutionResult(
            result.success, prepared.changed_paths, result.checks, result.failure,
            prepared.base_sha, prepared.patch_sha256, prepared.result_tree_sha,
        )


def _execute_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run policy-owned tests inside the isolated worker container")
    parser.add_argument("--execute", action="store_true", required=True)
    parser.add_argument("--checkout", required=True)
    parser.add_argument("--policy", required=True)
    parser.add_argument("--expected-base-sha", required=True)
    args = parser.parse_args(argv)
    try:
        policy_path = Path(args.policy)
        if policy_path.stat().st_size > 16_384:
            raise ValueError("Worker policy exceeds size limits")
        paths, commands, timeout, tree_sha, patch_sha, changed_paths = _validate_policy(
            json.loads(policy_path.read_text(encoding="utf-8"))
        )
        if set(changed_paths) - set(paths):
            raise ValueError("Expected changed paths exceed the task allowlist")
        result = run_trusted_tests_on_prepared_checkout(
            args.checkout,
            expected_base_sha=args.expected_base_sha,
            expected_tree_sha=tree_sha,
            expected_patch_sha256=patch_sha,
            expected_changed_paths=changed_paths,
            trusted_test_commands=commands,
            command_timeout_seconds=timeout,
            verify_tree=False,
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
