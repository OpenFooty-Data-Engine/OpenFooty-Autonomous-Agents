"""Gated production coordinator cycle wiring trusted control-plane components.

The host orchestrator handles repository reads, provider requests and GitHub
publication. Untrusted patch application and test execution happen only in the
credential-free isolated Docker worker.
"""
from __future__ import annotations

import ast
import base64
from dataclasses import replace
from datetime import datetime, timezone
import json
import hashlib
import logging
import sys
import os
import re
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any

from openfooty_agents.contracts.role_contract import ALLOWED_REPOSITORIES, REVIEW_ONLY_REPOSITORIES
from openfooty_agents.policies.access_policy import (
    APP_PROFILE, ENGINE_PROFILE, SANDBOX_PROFILE, MAX_TARGETS, safe_relative,
    resolve_scoped_path,
)
from openfooty_agents.coordinator.github_checks import is_control_plane_reconciliation_check
from openfooty_agents.coordinator.review import (
    ReviewCheckpoint, decode_review_checkpoint, encode_review_checkpoint,
    reconcile_review_once,
)
from openfooty_agents.coordinator.runtime import run_cycle
from openfooty_agents.coordinator.ledger import mutate_snapshot, recover_expired_claims
from openfooty_agents.coordinator.scheduler import Task, TaskStatus, WorkItem, select_ready_tasks
from openfooty_agents.coordinator.worker import ExecutionOutcome
from openfooty_agents.execution.isolated_worker import run_isolated_patch
from openfooty_agents.integrations.github_completion import GitHubCompletionEvidenceReader
from openfooty_agents.integrations.github_ledger import GitHubContentsLedgerStore
from openfooty_agents.integrations.github_pr_publisher import (
    GitHubPullRequestPublisher, PublishError,
)
from openfooty_agents.providers.code_patch_agent import (
    SANDBOX_ACCEPTANCE_REPAIR_FEEDBACK,
    generate_code_patch_proposal_for_role,
)
from openfooty_agents.providers.code_patch import PatchProposalError
from openfooty_agents.providers.routing import FailureKind
from openfooty_agents.coordinator.github_merge_runtime import API, GitHubAPI, PublisherGitHubAPI, execute_gate, load_policy as load_merge_policy
from openfooty_agents.coordinator.github_request_governor import GitHubRequestGovernor, persist_cooldown_state, restore_cooldowns
from openfooty_agents.coordinator.autonomous_auditor import audit_and_submit_review
from openfooty_agents.recon.scanner import scan_repository


class RuntimeConfigurationError(ValueError):
    """Missing or invalid owner-controlled production runtime configuration."""


class RepositoryCheckoutError(RuntimeError):
    """A safe failure while obtaining a read-only target checkout."""


_PATCH_AGENT_VALUE_ERROR_CATEGORIES = {
    "Unknown agent role": "unknown_agent_role",
    "This agent seat is not authorized to propose code patches": "role_not_authorized_for_patch",
    "This role has no configured code-generation task profile": "missing_role_task_profile",
    "Role provider override includes an unapproved provider": "unapproved_role_provider_override",
    "At least one explicitly configured provider is required": "missing_role_provider_order",
    "Task title is invalid": "invalid_patch_task_title",
    "Acceptance criteria are invalid or exceed bounded count/size limits": "invalid_patch_acceptance_criteria",
    "An explicit unique bounded path allowlist is required": "invalid_patch_path_allowlist",
    "Source file inputs must be strings and exactly match the task path allowlist": "patch_source_scope_mismatch",
    "Source file inputs must be text keyed by path": "invalid_patch_source_types",
    "Scoped source context exceeds the size limit": "patch_source_context_too_large",
    "Repository reconnaissance context exceeds the size limit": "recon_context_too_large",
    "Patch repair feedback is not an approved fixed diagnostic": "unapproved_patch_repair_feedback",
    "Complete patch prompt exceeds the bounded request size": "patch_prompt_too_large",
}


def _safe_patch_agent_value_error(exc: ValueError) -> tuple[str, str]:
    """Map fixed internal validation errors to safe, content-free diagnostics."""
    message = str(exc)
    category = _PATCH_AGENT_VALUE_ERROR_CATEGORIES.get(
        message, "unclassified_patch_agent_value_error",
    )
    return category, "Patch generation rejected a fixed configuration or input contract"



def _is_transient_auditor_failure(detail: str) -> bool:
    """Recognize only normalized transient model outages eligible for deferral."""
    if not isinstance(detail, str) or not detail.startswith((
        "auditor_provider_unavailable_", "auditor_model_unavailable_",
    )):
        return False
    return "transient" in detail.split("_")


def select_sandbox_settled_tasks(tasks, sandbox_repository: str):
    """Select only settled tasks belonging to the sandbox execution repository.

    The shared ledger also stores evidence-review tasks for the control-plane
    repository; those records must not be validated as sandbox work items.
    """
    return tuple(task for task in tasks if task.repository == sandbox_repository)


def select_merge_reconciliation_candidates(tasks, eligible_open_prs):
    """Select only ledger tasks whose PR is currently open and intake-eligible.

    COMPLETED means exact-head review/check evidence is complete, not that the
    PR has merged. Such tasks must remain eligible for the guarded merge gate.
    The live intake inventory distinguishes approved-but-open work from merged
    historical records without spending one publisher GET per old PR.
    """
    candidates = []
    for task in tasks:
        if task.status not in (TaskStatus.AWAITING_REVIEW, TaskStatus.COMPLETED) or not task.checkpoint:
            continue
        try:
            checkpoint = decode_review_checkpoint(task.checkpoint)
        except ValueError:
            continue
        if (checkpoint.repository, checkpoint.pull_request) in eligible_open_prs:
            candidates.append(task)
    return tuple(sorted(
        candidates,
        key=lambda task: (getattr(task, "priority", 0), task.task_id),
        reverse=True,
    ))


def load_review_queue_with_retry(store, eligible_open_prs, *, max_attempts: int = 4, delay_seconds: float = 0.2):
    """Re-read the durable ledger briefly after intake to tolerate GitHub read-after-write lag.

    Every candidate is selected from a fresh read and still passes the normal
    exact-head review and merge gates. Retries never manufacture queue entries.
    """
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or not 1 <= max_attempts <= 8:
        raise ValueError("Review queue read attempts must be between one and eight")
    if isinstance(delay_seconds, bool) or not isinstance(delay_seconds, (int, float)) or not 0 <= delay_seconds <= 2:
        raise ValueError("Review queue retry delay must be between zero and two seconds")
    snapshot = None
    candidates = ()
    for attempt in range(max_attempts):
        snapshot = store.load().snapshot
        candidates = select_merge_reconciliation_candidates(snapshot.tasks, eligible_open_prs)
        if candidates or not eligible_open_prs or attempt + 1 >= max_attempts:
            break
        time.sleep(delay_seconds * (attempt + 1))
    return snapshot, candidates

def load_runtime_policy(raw: str) -> dict[str, Any]:
    """Parse owner-maintained policy; no task or model text can set test commands."""
    try:
        payload = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        raise RuntimeConfigurationError("Runtime policy must be valid JSON") from None
    if not isinstance(payload, dict) or set(payload) != {"trusted_submitter_logins", "auditor_logins", "repositories"}:
        raise RuntimeConfigurationError("Runtime policy schema is invalid")
    submitters = payload["trusted_submitter_logins"]
    auditors = payload["auditor_logins"]
    repositories = payload["repositories"]
    if (
        not isinstance(submitters, list) or not submitters
        or any(not isinstance(login, str) or not login.strip() for login in submitters)
        or len(submitters) != len(set(submitters))
    ):
        raise RuntimeConfigurationError("A unique trusted task submitter allowlist is required")
    if (
        not isinstance(auditors, list) or not auditors
        or any(not isinstance(login, str) or not login.strip() for login in auditors)
        or len(auditors) != len(set(auditors))
    ):
        raise RuntimeConfigurationError("A unique trusted auditor allowlist is required")
    if not isinstance(repositories, dict) or not repositories:
        raise RuntimeConfigurationError("At least one target repository policy is required")
    if set(repositories) - ALLOWED_REPOSITORIES:
        raise RuntimeConfigurationError("Runtime policy includes an unapproved repository")
    if set(repositories) & REVIEW_ONLY_REPOSITORIES:
        raise RuntimeConfigurationError("Runtime policy assigns an execution profile to a review-only repository")
    for repository, policy in repositories.items():
        if not isinstance(policy, dict) or set(policy) - {
            "required_checks", "trusted_test_commands", "command_timeout_seconds",
            "owner_signoff_required", "owner_logins",
        } or not {"required_checks", "trusted_test_commands", "command_timeout_seconds"}.issubset(policy):
            raise RuntimeConfigurationError(f"Execution policy is invalid for {repository}")
        checks = policy["required_checks"]
        commands = policy["trusted_test_commands"]
        timeout = policy["command_timeout_seconds"]
        if (
            not isinstance(checks, list) or not checks
            or any(not isinstance(item, str) or not item.strip() for item in checks)
            or len(checks) != len(set(checks))
        ):
            raise RuntimeConfigurationError(f"Required checks are invalid for {repository}")
        if (
            not isinstance(commands, list) or not commands
            or any(
                not isinstance(command, list) or not command
                or any(not isinstance(part, str) or not part for part in command)
                for command in commands
            )
        ):
            raise RuntimeConfigurationError(f"Trusted test commands are invalid for {repository}")
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 900:
            raise RuntimeConfigurationError(f"Command timeout is invalid for {repository}")
        owner_required = policy.get("owner_signoff_required", False)
        owner_logins = policy.get("owner_logins", [])
        if not isinstance(owner_required, bool) or not isinstance(owner_logins, list):
            raise RuntimeConfigurationError(f"Owner sign-off policy is invalid for {repository}")
        if any(not isinstance(login, str) or not login.strip() for login in owner_logins) or len(owner_logins) != len(set(owner_logins)):
            raise RuntimeConfigurationError(f"Owner login allowlist is invalid for {repository}")
        if owner_required and not owner_logins:
            raise RuntimeConfigurationError(f"Required owner sign-off needs owner logins for {repository}")
    return payload


def require_sandbox_only_policy(policy: dict[str, Any]) -> dict[str, Any]:
    """Fail closed unless production execution is explicitly sandbox-only."""
    repositories = policy.get("repositories") if isinstance(policy, dict) else None
    if not isinstance(repositories, dict) or set(repositories) != {SANDBOX_PROFILE.repository}:
        raise RuntimeConfigurationError(
            "Production execution is restricted to the sandbox repository",
        )
    return policy


def _git_checkout(repository: str, token: str, destination: Path, *, ref: str = "main") -> str:
    if repository not in ALLOWED_REPOSITORIES:
        raise RepositoryCheckoutError("Target repository is outside the approved allowlist")
    if not token.strip():
        raise RepositoryCheckoutError("A read-only target repository token is required")
    if (
        not isinstance(ref, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,239}", ref)
        or ".." in ref or "//" in ref or ref.endswith(("/", "."))
    ):
        raise RepositoryCheckoutError("Requested checkout ref is invalid")
    owner, name = repository.split("/", 1)
    encoded = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    with tempfile.TemporaryDirectory(prefix="openfooty-git-home-") as home:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": home,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {encoded}",
        }
        result = subprocess.run(
            [
                "git", "clone", "--depth", "1", "--branch", ref,
                f"https://github.com/{owner}/{name}.git", str(destination),
            ],
            shell=False, check=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180, env=env,
        )
    if result.returncode:
        raise RepositoryCheckoutError(
            f"Read-only checkout failed (git exit {result.returncode})"
        )
    head = subprocess.run(
        ["git", "-C", str(destination), "rev-parse", "HEAD"],
        shell=False, check=False, capture_output=True, text=True, timeout=15,
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(destination)},
    )
    value = head.stdout.strip()
    if head.returncode or len(value) != 40:
        raise RepositoryCheckoutError("Target checkout did not provide a valid commit SHA")
    return value


def _build_reconnaissance_context(report: dict[str, Any], *, expected_scan_id: str, expected_base_sha: str) -> str:
    """Build a small, secret-safe context packet from the mandatory repository scan."""
    git = report.get("git")
    safe_context = report.get("safe_project_context")
    if (
        report.get("scan_id") != expected_scan_id
        or not isinstance(git, dict)
        or git.get("head_sha") != expected_base_sha
        or not isinstance(safe_context, dict)
    ):
        raise RuntimeConfigurationError("Task reconnaissance does not match the claimed base commit")
    allowed_names = {
        "README.md", "AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md",
        "pyproject.toml", "pytest.ini", "tox.ini", "requirements.txt", "Makefile",
        "package.json", "Cargo.toml", "go.mod",
    }
    selected_context = {}
    remaining = 4_000
    for path, content in sorted(safe_context.items()):
        if (
            not isinstance(path, str) or Path(path).name not in allowed_names
            or not isinstance(content, str) or remaining <= 0
        ):
            continue
        excerpt = content[:remaining]
        if excerpt:
            selected_context[path] = excerpt
            remaining -= len(excerpt)
    summary = {
        "repository": report.get("repository"),
        "scan_id": expected_scan_id,
        "head_sha": expected_base_sha,
        "top_level_entries": [str(item)[:100] for item in report.get("top_level_entries", [])[:25]],
        "category_counts": report.get("category_counts", {}),
        "workflow_files": [str(item)[:120] for item in report.get("workflow_files", [])[:12]],
        "test_paths": [str(item)[:120] for item in report.get("test_paths", [])[:12]],
        "manifest_and_config_files": [str(item)[:120] for item in report.get("manifest_and_config_files", [])[:12]],
        "agent_instruction_files": [str(item)[:120] for item in report.get("agent_instruction_files", [])[:8]],
        "safe_project_context": selected_context,
    }
    encoded = json.dumps(summary, sort_keys=True, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > 16_000:
        raise RuntimeConfigurationError("Repository reconnaissance summary exceeds the prompt limit")
    return encoded


# A model may need more than one correction to produce a diff that applies to
# the exact checkout. Keep this bounded: each proposal uses a fresh checkout,
# and only known patch/semantic failures are eligible for another proposal.
_MAX_PATCH_PROPOSAL_ATTEMPTS = 3


_ISOLATED_FAILURES = {
    "Patch failed git apply --check",
    "Patch could not be applied",
    "Patch applied no file changes",
    "Applied patch changed paths outside the task allowlist",
    "Could not capture the pre-test Git tree",
    "Test command is not in the trusted executable allowlist",
    "Trusted test command timed out",
    "A trusted test command failed",
    "At least one trusted test command is required",
    "Tests modified the verified checkout",
    "Tests modified the staged Git tree",
    "Could not verify tested Git tree",
}


def _patch_repair_feedback(execution) -> str:
    """Give the engineer actionable, bounded feedback from patch and test failures.

    Test output originates in the credential-free isolated worker. It is still
    treated as untrusted data by the model prompt and is never written to logs
    or the durable task ledger.
    """
    if execution.failure == "Patch applied no file changes":
        return "The previous diff applied no file changes. Produce a real, non-empty change to the requested file."
    if execution.failure in {"Patch failed git apply --check", "Patch could not be applied"}:
        return "The previous diff did not apply to the exact base revision. Rebuild it using exact source lines and correct unified-diff hunk line numbers."
    if execution.failure != "A trusted test command failed":
        return ""

    parts = [
        "The patch applied, but a trusted test command failed. Diagnose the failure, "
        "correct the implementation or tests without weakening acceptance criteria, "
        "and return a complete replacement patch."
    ]
    for index, check in enumerate(getattr(execution, "checks", ())):
        if getattr(check, "returncode", 0) == 0:
            continue
        output = getattr(check, "output", "")
        if not isinstance(output, str) or not output.strip():
            continue
        output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
        output = "".join(char for char in output if char in "\n\r\t" or ord(char) >= 32)
        output = output[-6_000:]
        parts.append(
            f"Untrusted output from failing trusted check {index + 1} "
            f"(exit code {check.returncode}):\n{output}"
        )
    return "\n\n".join(parts)[:10_000]






def _validate_sandbox_acceptance_patch(task, original_files: dict[str, str], changed_files: dict[str, str]) -> bool:
    """Enforce the deterministic semantic contract for the nested-JSON sandbox task.

    A syntactically valid diff and passing generic test command are not proof that
    the task's requested test was implemented. This narrow validator is keyed to
    the immutable work-item ID and runs before any PR can be published.
    """
    required_item = "sandbox-acceptance-tests-retry-18"
    if (
        task.repository != SANDBOX_PROFILE.repository
        or not any(item.item_id == required_item for item in task.work_items)
    ):
        return True

    target = "tests/test_agent_sandbox.py"
    if set(original_files) != {target} or set(changed_files) != {target}:
        return False
    before, after = original_files[target], changed_files[target]
    try:
        before_tree = ast.parse(before)
        after_tree = ast.parse(after)
    except (SyntaxError, TypeError):
        return False

    def acceptance_class(tree):
        return next((node for node in tree.body
                     if isinstance(node, ast.ClassDef)
                     and node.name == "AgentSandboxAcceptanceTests"), None)

    before_class, after_class = acceptance_class(before_tree), acceptance_class(after_tree)
    if before_class is None or after_class is None:
        return False
    before_methods = [node for node in before_class.body
                      if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and node.name.startswith("test_")]
    after_methods = [node for node in after_class.body
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and node.name.startswith("test_")]
    added = [node for node in after_methods
             if node.name == "test_json_round_trip_preserves_nested_data"]
    if len(added) != 1 or [node.name for node in after_methods] != (
        [node.name for node in before_methods] + [added[0].name]
    ):
        return False
    preserved = next((node for node in before_methods
                      if node.name == "test_sandbox_is_ready_for_controlled_agent_work"), None)
    updated_preserved = next((node for node in after_methods
                              if node.name == "test_sandbox_is_ready_for_controlled_agent_work"), None)
    if preserved is None or updated_preserved is None:
        return False
    if ast.get_source_segment(before, preserved) != ast.get_source_segment(after, updated_preserved):
        return False

    json_imports = [node for node in ast.walk(after_tree)
                    if isinstance(node, ast.Import)
                    for alias in node.names if alias.name == "json"]
    module_json_imports = [node for node in after_tree.body
                           if isinstance(node, ast.Import)
                           and len(node.names) == 1
                           and node.names[0].name == "json"
                           and node.names[0].asname is None]
    if len(json_imports) != 1 or len(module_json_imports) != 1:
        return False
    if any(isinstance(node, ast.ImportFrom) and node.module == "json"
           for node in ast.walk(after_tree)):
        return False

    method = added[0]
    if len(method.body) != 4:
        return False
    assignments = {}
    for statement in method.body[:3]:
        if (not isinstance(statement, ast.Assign) or len(statement.targets) != 1
                or not isinstance(statement.targets[0], ast.Name)):
            return False
        name = statement.targets[0].id
        if name in assignments:
            return False
        assignments[name] = statement.value
    if set(assignments) != {"data", "encoded", "decoded"}:
        return False

    data = assignments["data"]
    if not isinstance(data, ast.Dict):
        return False
    keys = [key.value for key in data.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)]
    values = dict(zip(keys, data.values))
    if set(keys) != {"match", "goals", "metadata"} or len(keys) != 3:
        return False
    if not isinstance(values["match"], ast.Dict) or not values["match"].keys:
        return False
    if not isinstance(values["goals"], ast.List) or not values["goals"].elts:
        return False
    if not all(isinstance(value, ast.Constant)
               and isinstance(value.value, (int, float))
               and not isinstance(value.value, bool) for value in values["goals"].elts):
        return False
    if not isinstance(values["metadata"], ast.Dict) or not values["metadata"].keys:
        return False

    def call_is(node, module, function, argument, *, sort_keys=False):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == module and node.func.attr == function
                and len(node.args) == 1 and isinstance(node.args[0], ast.Name)
                and node.args[0].id == argument):
            return False
        if sort_keys:
            return (len(node.keywords) == 1
                    and node.keywords[0].arg == "sort_keys"
                    and isinstance(node.keywords[0].value, ast.Constant)
                    and node.keywords[0].value.value is True)
        return not node.keywords

    if not call_is(assignments["encoded"], "json", "dumps", "data", sort_keys=True):
        return False
    if not call_is(assignments["decoded"], "json", "loads", "encoded"):
        return False
    assertion = method.body[3]
    return (
        isinstance(assertion, ast.Expr)
        and isinstance(assertion.value, ast.Call)
        and isinstance(assertion.value.func, ast.Attribute)
        and isinstance(assertion.value.func.value, ast.Name)
        and assertion.value.func.value.id == "self"
        and assertion.value.func.attr == "assertEqual"
        and len(assertion.value.args) == 2
        and all(isinstance(arg, ast.Name) for arg in assertion.value.args)
        and [arg.id for arg in assertion.value.args] == ["decoded", "data"]
        and not assertion.value.keywords
    )

def _isolated_execution_diagnostic(execution) -> dict[str, Any]:
    """Return safe, structured worker failure evidence without test output."""
    failure = execution.failure if execution.failure in _ISOLATED_FAILURES else "unclassified_worker_failure"
    return {
        "event": "isolated_patch_execution_failed",
        "failure": failure,
        "changed_paths": list(execution.changed_paths),
        "check_returncodes": [int(check.returncode) for check in execution.checks],
    }


class ProductionExecutor:
    """Generate a scoped patch, execute it in Docker, and publish a review PR."""

    def __init__(self, *, read_token: str, publisher_token: str, runtime_policy: str, image: str, reconnaissance_reports: dict[str, Any] | None = None):
        self.read_token = read_token
        self.publisher_token = publisher_token
        self.runtime_policy_raw = runtime_policy
        self.image = image
        self.reconnaissance_reports = reconnaissance_reports if reconnaissance_reports is not None else {}

    def __call__(self, task) -> ExecutionOutcome:
        try:
            if not self.publisher_token.strip():
                return ExecutionOutcome(
                    False, FailureKind.CONFIGURATION,
                    "A separate target-repository publisher token is required",
                )
            policy = load_runtime_policy(self.runtime_policy_raw)
            repository_policy = policy["repositories"].get(task.repository)
            if repository_policy is None:
                return ExecutionOutcome(
                    False, FailureKind.CONFIGURATION,
                    "No reviewed execution policy exists for the target repository",
                )
            allowed_paths = tuple(dict.fromkeys(
                path for item in task.work_items for path in item.paths
            ))
            profile = {
                APP_PROFILE.repository: APP_PROFILE,
                ENGINE_PROFILE.repository: ENGINE_PROFILE,
                SANDBOX_PROFILE.repository: SANDBOX_PROFILE,
            }.get(task.repository)
            if (
                profile is None or not allowed_paths or len(allowed_paths) > MAX_TARGETS
                or not all(safe_relative(path, profile) for path in allowed_paths)
            ):
                return ExecutionOutcome(False, FailureKind.PERMISSION,
                    "Task paths failed the target repository access policy")
            recon_report = self.reconnaissance_reports.get(task.task_id)
            if not isinstance(recon_report, dict):
                return ExecutionOutcome(False, FailureKind.PERMISSION,
                    "Mandatory repository reconnaissance report is missing")
            repository_context = _build_reconnaissance_context(
                recon_report, expected_scan_id=task.reconnaissance_sha,
                expected_base_sha=task.reconnaissance_base_sha,
            )
            # The owner has explicitly authorised unattended merges for every risk tier.
            # Sensitive paths are classified by the merge gate and require the complete
            # exact-head check inventory plus independent auditor approval instead.
            owner_required = False

            with tempfile.TemporaryDirectory(prefix="openfooty-agent-task-") as temp:
                repair_feedback = (
                    SANDBOX_ACCEPTANCE_REPAIR_FEEDBACK
                    if task.repository == SANDBOX_PROFILE.repository
                    and any(item.item_id == "sandbox-acceptance-tests-retry-18" for item in task.work_items)
                    else ""
                )
                execution = None
                proposal = None
                checkout = None
                base_sha = ""
                # One bounded repair is permitted only for a no-op or a diff
                # that cannot apply to the exact scanned base. Each proposal is
                # tested in a fresh checkout so failed application cannot taint
                # the next attempt. Path-policy and trusted-test failures remain
                # fail-closed and are never retried automatically.
                for proposal_attempt in range(_MAX_PATCH_PROPOSAL_ATTEMPTS):
                    checkout = Path(temp) / f"checkout-{proposal_attempt}"
                    checkout_ref = task.repair_branch if task.repair_pull_request is not None else "main"
                    base_sha = _git_checkout(
                        task.repository, self.read_token, checkout, ref=checkout_ref,
                    )
                    if task.repair_pull_request is not None and base_sha != task.repair_head_sha:
                        return ExecutionOutcome(
                            False, FailureKind.TRANSIENT,
                            "Reviewed PR branch moved after repair reconnaissance; rescan before retrying",
                        )
                    if base_sha != task.reconnaissance_base_sha:
                        return ExecutionOutcome(
                            False, FailureKind.TRANSIENT,
                            "Target main branch moved after reconnaissance; retry with a fresh scan",
                        )
                    source_files = {}
                    for relative in allowed_paths:
                        try:
                            path = resolve_scoped_path(checkout, relative, profile)
                        except ValueError:
                            return ExecutionOutcome(
                                False, FailureKind.PERMISSION,
                                "Task scope contains a symbolic link or escapes the repository checkout",
                            )
                        if path.exists():
                            if not path.is_file() or path.stat().st_size > 256_000:
                                return ExecutionOutcome(
                                    False, FailureKind.INVALID_OUTPUT,
                                    "A scoped source file is not a bounded regular text file",
                                )
                            source_files[relative] = path.read_text(encoding="utf-8")
                        else:
                            source_files[relative] = ""

                    try:
                        proposal = generate_code_patch_proposal_for_role(
                            role=task.role,
                            title=task.title,
                            acceptance_criteria=task.acceptance_criteria,
                            allowed_paths=allowed_paths,
                            source_files=source_files,
                            repository_context=repository_context,
                            repair_feedback=repair_feedback,
                        )
                    except PatchProposalError as exc:
                        return ExecutionOutcome(False, FailureKind.INVALID_OUTPUT,
                            f"Model proposal rejected by patch contract: {exc}")
                    except ValueError as exc:
                        category, safe_reason = _safe_patch_agent_value_error(exc)
                        logging.getLogger(__name__).warning(
                            "OPENFOOTY_PATCH_AGENT_CONFIGURATION_DIAGNOSTIC category=%s role=%s",
                            category, task.role,
                        )
                        return ExecutionOutcome(
                            False, FailureKind.CONFIGURATION,
                            f"{safe_reason} (category={category})",
                        )
                    execution = run_isolated_patch(
                        proposal,
                        checkout=checkout,
                        expected_base_sha=base_sha,
                        allowed_paths=allowed_paths,
                        trusted_test_commands=repository_policy["trusted_test_commands"],
                        image=self.image,
                        container_timeout_seconds=min(
                            1020, repository_policy["command_timeout_seconds"] + 30,
                        ),
                    )
                    # The sandbox evidence must identify the exact checkout HEAD.
                    # For in-place repair this is the old PR head, not the PR's
                    # immutable main-branch base stored in the review checkpoint.
                    if execution.success and execution.base_sha != base_sha:
                        return ExecutionOutcome(
                            False, FailureKind.INVALID_OUTPUT,
                            "Isolated execution evidence does not match the exact checked-out base",
                        )
                    if execution.success:
                        changed_files = {}
                        for relative in execution.changed_paths:
                            try:
                                path = resolve_scoped_path(checkout, relative, profile)
                            except ValueError:
                                return ExecutionOutcome(
                                    False, FailureKind.PERMISSION,
                                    "Validated patch output contains a symbolic link or escapes the checkout",
                                )
                            if not path.is_file():
                                return ExecutionOutcome(
                                    False, FailureKind.PERMISSION,
                                    "Validated patch produced a non-regular file",
                                )
                            changed_files[relative] = path.read_text(encoding="utf-8")
                        if not _validate_sandbox_acceptance_patch(task, source_files, changed_files):
                            logging.getLogger(__name__).info(
                                "OPENFOOTY_SEMANTIC_VALIDATION_DIAGNOSTIC %s",
                                json.dumps({
                                    "event": "sandbox_acceptance_validation_failed",
                                    "attempt": proposal_attempt + 1,
                                    "changed_paths": list(execution.changed_paths),
                                }, sort_keys=True),
                            )
                            if proposal_attempt + 1 < _MAX_PATCH_PROPOSAL_ATTEMPTS:
                                repair_feedback = SANDBOX_ACCEPTANCE_REPAIR_FEEDBACK
                                continue
                            return ExecutionOutcome(
                                False, FailureKind.INVALID_OUTPUT,
                                "Patch did not satisfy the deterministic sandbox acceptance criteria after bounded repair attempts",
                            )
                        break
                    diagnostic = _isolated_execution_diagnostic(execution)
                    logging.getLogger(__name__).info(
                        "OPENFOOTY_ISOLATED_EXECUTION_DIAGNOSTIC %s",
                        json.dumps(diagnostic, sort_keys=True),
                    )
                    repair_feedback = _patch_repair_feedback(execution)
                    if proposal_attempt + 1 < _MAX_PATCH_PROPOSAL_ATTEMPTS and repair_feedback:
                        continue
                    return ExecutionOutcome(
                        False, FailureKind.INVALID_OUTPUT,
                        "Isolated patch validation or trusted tests did not pass",
                    )
                if execution is None or not execution.success or proposal is None or checkout is None:
                    return ExecutionOutcome(
                        False, FailureKind.INVALID_OUTPUT,
                        "Isolated patch validation or trusted tests did not pass",
                    )
                checks = tuple(repository_policy["required_checks"])
                auditors = tuple(policy["auditor_logins"])
                # Validate the complete checkpoint shape before creating a PR.
                owner_logins = tuple(repository_policy.get("owner_logins", ()))
                # The execution base is the checked-out PR head. The review checkpoint
                # remains anchored to the PR's original main-branch base.
                pr_base_sha = (
                    task.repair_pr_base_sha
                    if task.repair_pull_request is not None
                    else base_sha
                )
                encode_review_checkpoint(ReviewCheckpoint(
                    repository=task.repository, pull_request=(
                        task.repair_pull_request
                        if task.repair_pull_request is not None else 1
                    ),
                    tested_base_sha=pr_base_sha,
                    tested_tree_sha=execution.result_tree_sha,
                    required_checks=checks, auditor_logins=auditors,
                    owner_signoff_required=owner_required,
                    owner_logins=owner_logins if owner_required else (),
                ))
                publisher = GitHubPullRequestPublisher(self.publisher_token)
                if task.repair_pull_request is not None:
                    published = publisher.update_reviewed_pull_request(
                        repository=task.repository,
                        task_id=task.task_id,
                        pull_request=task.repair_pull_request,
                        branch=task.repair_branch,
                        expected_head_sha=task.repair_head_sha,
                        tested_base_sha=task.repair_pr_base_sha,
                        files=changed_files,
                        patch=proposal.patch,
                        execution=execution,
                    )
                else:
                    published = publisher.publish_pull_request(
                        repository=task.repository,
                        task_id=task.task_id,
                        base_branch="main",
                        base_sha=base_sha,
                        files=changed_files,
                        patch=proposal.patch,
                        execution=execution,
                        title=task.title[:200],
                        body=(
                            f"**Task:** {task.title}\n\n"
                            f"**Proposal:** {proposal.summary}\n\n"
                            f"**Acceptance criteria:**\n"
                            + "\n".join(f"- {item}" for item in task.acceptance_criteria)
                            + "\n\nCreated by the gated OpenFooty coordinator. "
                            "This PR requires normal checks and independent review."
                        )[:20_000],
                    )
                checkpoint = encode_review_checkpoint(ReviewCheckpoint(
                    repository=task.repository,
                    pull_request=published.pull_request_number,
                    tested_base_sha=pr_base_sha,
                    tested_tree_sha=execution.result_tree_sha,
                    required_checks=checks,
                    auditor_logins=auditors,
                    owner_signoff_required=owner_required,
                    owner_logins=owner_logins if owner_required else (),
                ))
                return ExecutionOutcome(
                    False,
                    message="Reviewable PR published; waiting for exact-head checks and independent review",
                    awaiting_review=True,
                    checkpoint=checkpoint,
                )
        except RuntimeConfigurationError:
            return ExecutionOutcome(
                False, FailureKind.CONFIGURATION,
                "Owner-controlled runtime policy is missing or invalid",
            )
        except RepositoryCheckoutError:
            return ExecutionOutcome(
                False, FailureKind.TRANSIENT,
                "Target repository checkout failed; operator diagnosis may be required",
            )
        except PublishError as exc:
            message = str(exc)
            kind = exc.kind
            if kind is FailureKind.UNKNOWN and (
                "Base branch moved" in message or "HTTP 5" in message
            ):
                kind = FailureKind.TRANSIENT
            return ExecutionOutcome(
                False, kind,
                "PR publication was rate limited; the task will be safely deferred"
                if kind is FailureKind.COOLDOWN
                else "PR publication failed; no task completion was recorded",
            )
        except Exception as exc:  # noqa: BLE001 - never persist exception contents
            kind = getattr(exc, "kind", FailureKind.UNKNOWN)
            try:
                kind = FailureKind(kind)
            except (TypeError, ValueError):
                kind = FailureKind.UNKNOWN
            return ExecutionOutcome(
                False, kind,
                f"Production executor failed ({type(exc).__name__}); operator diagnosis required",
            )



def _summarize_task_outcome(snapshot, attempted_task_ids: list[str]) -> str:
    """Return the durable task state, not merely whether orchestration exited."""
    if not attempted_task_ids:
        return "idle"
    statuses = {
        task.task_id: task.status
        for task in snapshot.tasks
        if task.task_id in set(attempted_task_ids)
    }
    if len(statuses) != len(set(attempted_task_ids)):
        return "unknown"
    values = set(statuses.values())
    if TaskStatus.FAILED in values:
        return "failed"
    if TaskStatus.BLOCKED in values:
        return "blocked"
    if TaskStatus.RUNNING in values:
        return "running"
    if TaskStatus.QUEUED in values:
        return "retry_pending"
    if TaskStatus.AWAITING_REVIEW in values:
        return "awaiting_review"
    if values == {TaskStatus.COMPLETED}:
        return "completed"
    return "unknown"


def _summarize_coordinator_outcome(snapshot, cycles: list[dict[str, Any]], attempted_task_ids: list[str]) -> str:
    """Include review-only reconciliation when no new dispatch occurred."""
    outcome = _summarize_task_outcome(snapshot, attempted_task_ids)
    if outcome != "idle":
        return outcome
    completed = {
        task_id for cycle in cycles for task_id in cycle.get("review_completed", [])
    }
    pending = {
        task_id for cycle in cycles for task_id in cycle.get("review_pending", [])
    }
    if pending:
        return "awaiting_review"
    if completed:
        return "completed"
    return "idle"



def _append_external_review_candidate(snapshot, task: Task) -> tuple[Any, bool]:
    """Append a new evidence generation without rewriting blocked history.

    Active review records may be refreshed when GitHub evidence changes. A
    blocked/failed record is immutable: changed evidence gets a deterministic
    generation-specific task ID, while identical evidence is never duplicated.
    """
    from openfooty_agents.coordinator.ledger import LedgerSnapshot

    checkpoint = decode_review_checkpoint(task.checkpoint)
    same_pr = []
    for prior in snapshot.tasks:
        if not prior.checkpoint:
            continue
        try:
            prior_checkpoint = decode_review_checkpoint(prior.checkpoint)
        except ValueError:
            continue
        if (
            prior_checkpoint.repository == checkpoint.repository
            and prior_checkpoint.pull_request == checkpoint.pull_request
        ):
            same_pr.append((prior, prior_checkpoint))

    # An exact checkpoint already exists in any state. Do not duplicate or
    # revive an exhausted/blocked historical record on every scheduled pass.
    for prior, prior_checkpoint in same_pr:
        if prior.checkpoint == task.checkpoint and prior.status in (
            TaskStatus.AWAITING_REVIEW, TaskStatus.COMPLETED,
        ):
            return snapshot, False

    # A live review record can move to a newer exact evidence generation.
    # Historical blocked/failed records are deliberately never rewritten.
    active = [
        prior for prior, _ in same_pr
        if prior.status in (TaskStatus.AWAITING_REVIEW, TaskStatus.COMPLETED)
    ]
    if len(active) > 1:
        raise ValueError("Multiple active review records exist for the same pull request")
    if active:
        prior = active[0]
        refreshed = replace(
            prior,
            checkpoint=task.checkpoint,
            work_items=task.work_items,
            title=task.title,
            acceptance_criteria=task.acceptance_criteria,
            status=TaskStatus.AWAITING_REVIEW,
            owner=None,
            last_error="",
        )
        tasks = tuple(
            refreshed if item.task_id == prior.task_id else item
            for item in snapshot.tasks
        )
        return LedgerSnapshot(tasks, snapshot.claims), True

    task_id = task.task_id
    existing_ids = {prior.task_id for prior in snapshot.tasks}
    if task_id in existing_ids:
        generation = hashlib.sha256(task.checkpoint.encode("utf-8")).hexdigest()[:16]
        task_id = f"{task.task_id}-{generation}"
    if task_id in existing_ids:
        prior = next(item for item in snapshot.tasks if item.task_id == task_id)
        if prior.checkpoint == task.checkpoint:
            return snapshot, False
        raise ValueError("Evidence-generation task ID collision")
    candidate = replace(task, task_id=task_id)
    return LedgerSnapshot(snapshot.tasks + (candidate,), snapshot.claims), True


def _safe_reconciliation_exception_reason(exc: Exception) -> str:
    """Retain fixed GitHub transport/HTTP reason codes without exposing payloads."""
    if not isinstance(exc, RuntimeError):
        return ""
    code = str(exc).split(";", 1)[0]
    if code in {
        "github_api_transport_error",
        "github_api_invalid_json",
        "github_api_expected_list",
        "github_graphql_error",
    }:
        return code
    if re.fullmatch(r"github_api_http_[1-5][0-9]{2}_[a-z_]+", code):
        return code
    return ""


def _close_pr_when_changes_are_already_on_main(
    api: GitHubAPI, prefix: str, number: int, head_sha: str,
    base_sha: str, live_main_sha: str,
) -> dict[str, Any] | None:
    """Close only when every PR-changed path has the identical final blob on main.

    This deliberately prefers false negatives over false positives: incomplete
    file/tree inventories, divergent bases, renames with a surviving old path,
    or any content mismatch leave the PR open for normal reconciliation.
    """
    changed = api.pages(f"{prefix}/pulls/{number}/files?per_page=100")
    if not changed or any(not isinstance(item, dict) for item in changed):
        return None
    paths = [item.get("filename") for item in changed]
    if any(not isinstance(path, str) or not path or path.startswith("/") or ".." in path.split("/") for path in paths):
        return None
    if len(paths) != len(set(paths)):
        return None

    # Only auto-close when the PR's original base is an ancestor of current main.
    comparison = api.get(f"{prefix}/compare/{base_sha}...{live_main_sha}")
    merge_base = (comparison.get("merge_base_commit") or {}).get("sha")
    if merge_base != base_sha or comparison.get("status") not in {"ahead", "identical"}:
        return None

    head_commit = api.get(f"{prefix}/commits/{head_sha}")
    main_commit = api.get(f"{prefix}/commits/{live_main_sha}")
    head_tree_sha = ((head_commit.get("commit") or {}).get("tree") or {}).get("sha", "")
    main_tree_sha = ((main_commit.get("commit") or {}).get("tree") or {}).get("sha", "")
    if not all(isinstance(value, str) and len(value) == 40 for value in (head_tree_sha, main_tree_sha)):
        return None
    head_tree = api.get(f"{prefix}/git/trees/{head_tree_sha}?recursive=1")
    main_tree = api.get(f"{prefix}/git/trees/{main_tree_sha}?recursive=1")
    if head_tree.get("truncated") is not False or main_tree.get("truncated") is not False:
        return None
    head_entries = head_tree.get("tree")
    main_entries = main_tree.get("tree")
    if not isinstance(head_entries, list) or not isinstance(main_entries, list):
        return None
    head_files = {item.get("path"): item for item in head_entries if isinstance(item, dict)}
    main_files = {item.get("path"): item for item in main_entries if isinstance(item, dict)}
    if len(head_files) != len(head_entries) or len(main_files) != len(main_entries):
        return None

    for item in changed:
        path = item["filename"]
        status = item.get("status")
        head_entry, main_entry = head_files.get(path), main_files.get(path)
        if status == "removed":
            if head_entry is not None or main_entry is not None:
                return None
        elif status in {"added", "modified", "renamed", "changed", "copied"}:
            if (
                not isinstance(head_entry, dict) or not isinstance(main_entry, dict)
                or head_entry.get("type") != "blob" or main_entry.get("type") != "blob"
                or head_entry.get("sha") != main_entry.get("sha")
            ):
                return None
        else:
            return None
        previous = item.get("previous_filename")
        if status == "renamed" and (not isinstance(previous, str) or previous in main_files):
            return None

    # Revalidate both moving references immediately before the state-changing call.
    current_main = (api.get(f"{prefix}/branches/main").get("commit") or {}).get("sha")
    current_pr = api.get(f"{prefix}/pulls/{number}")
    if (
        current_main != live_main_sha
        or current_pr.get("state") != "open"
        or (current_pr.get("head") or {}).get("sha") != head_sha
        or (current_pr.get("base") or {}).get("ref") != "main"
        or (current_pr.get("base") or {}).get("sha") != base_sha
    ):
        return None
    closed, _ = api.request(
        "PATCH", f"{API}{prefix}/pulls/{number}", {"state": "closed"},
    )
    if not isinstance(closed, dict) or closed.get("state") != "closed":
        return None
    # A comment is explanatory only; failure to post it must not undo closure.
    try:
        api.request(
            "POST", f"{API}{prefix}/issues/{number}/comments",
            {"body": (
                "Automatically closed as superseded: every file changed by this PR "
                "has the identical final content on the current main branch. "
                f"Verified main commit: {live_main_sha}. No PR changes were merged by this action."
            )},
        )
    except Exception:  # noqa: BLE001 - closure is already confirmed by GitHub
        pass
    return {"status": "closed_as_already_present_on_main", "main_sha": live_main_sha, "changed_files": paths}


def _register_external_review_candidates(
    store, api: GitHubAPI, policy_path: Path, *,
    include_merged: bool = False, allow_branch_update: bool = True,
) -> list[dict[str, Any]]:
    """Create ledger checkpoints only from independently verifiable exact-head GitHub evidence.

    This is a review-only intake path: it never queues work for an execution agent.
    Open candidates must be non-draft and based on the current allowed branch.
    When include_merged is enabled, closed/merged candidates are checked against
    the immutable PR-head parent rather than the moving current base branch.
    All candidates require a completed PR workflow bound to that base and every
    required check successful on the exact head. High-risk PRs additionally
    require a complete check inventory before registration.
    """
    raw_policy = json.loads(Path(policy_path).read_text(encoding="utf-8"))
    repositories = tuple(raw_policy.get("review_intake_repositories", ()))
    if not repositories:
        return []
    results: list[dict[str, Any]] = []
    for repository in repositories:
        try:
            policy = load_merge_policy(str(policy_path), repository)
            owner, name = repository.split("/", 1)
            prefix = f"/repos/{owner}/{name}"
            stage = "pull_request_list"
            pull_state = "all" if include_merged else "open"
            # Include non-main and draft PRs in the inventory so they receive an
            # explicit waiting reason instead of disappearing from automation.
            pull_requests = api.pages(f"{prefix}/pulls?state={pull_state}&per_page=100")
            for listed in pull_requests:
                number = listed.get("number")
                if isinstance(number, bool) or not isinstance(number, int) or number < 1:
                    continue
                stage = "pull_request_snapshot"
                try:
                    pr = api.get(f"{prefix}/pulls/{number}")
                    is_merged = pr.get("state") == "closed" and pr.get("merged") is True
                    is_open = pr.get("state") == "open" and pr.get("merged") is not True
                    base_branch = (pr.get("base") or {}).get("ref", "")
                    if include_merged:
                        # The review-only reconciler repairs only already-recorded
                        # merged-PR history; it must not become a broad PR intake job.
                        if not is_merged or base_branch != "main":
                            continue
                    else:
                        if not is_open:
                            continue
                        if pr.get("draft") is True:
                            results.append({
                                "repository": repository, "pull_request": number,
                                "status": "draft_not_reviewable",
                            })
                            continue
                        if base_branch != "main":
                            results.append({
                                "repository": repository, "pull_request": number,
                                "status": "waiting_for_allowed_base_branch",
                                "base_branch": str(base_branch)[:120],
                            })
                            continue
                    head = (pr.get("head") or {}).get("sha", "")
                    base = (pr.get("base") or {}).get("sha", "")
                    if not isinstance(head, str) or len(head) != 40:
                        continue
                    if is_merged:
                        # The final commit may be several commits ahead of the
                        # tested base. GitHub returns PR commits oldest-first;
                        # the first PR commit's sole parent is the branch base.
                        pr_commits = api.pages(
                            f"{prefix}/pulls/{number}/commits?per_page=100",
                        )
                        first_commit = pr_commits[0] if pr_commits else {}
                        last_commit = pr_commits[-1] if pr_commits else {}
                        parents = first_commit.get("parents", [])
                        if (
                            last_commit.get("sha") != head
                            or not isinstance(parents, list) or len(parents) != 1
                            or not isinstance(parents[0], dict)
                        ):
                            results.append({
                                "repository": repository, "pull_request": number,
                                "status": "invalid_merged_commit_lineage",
                            })
                            continue
                        base = parents[0].get("sha", "")
                        if not isinstance(base, str) or len(base) != 40:
                            results.append({
                                "repository": repository, "pull_request": number,
                                "status": "invalid_merged_commit_lineage",
                            })
                            continue
                    else:
                        if not isinstance(base, str) or len(base) != 40:
                            continue
                        stage = "base_branch_snapshot"
                        live_base = api.get(f"{prefix}/branches/main").get("commit", {}).get("sha", "")
                        if not isinstance(live_base, str) or len(live_base) != 40:
                            results.append({
                                "repository": repository, "pull_request": number,
                                "status": "current_base_unavailable",
                            })
                            continue
                        if base != live_base:
                            superseded = _close_pr_when_changes_are_already_on_main(
                                api, prefix, number, head, base, live_base,
                            )
                            if superseded is not None:
                                results.append({
                                    "repository": repository, "pull_request": number,
                                    **superseded,
                                })
                                continue
                            head_repository = ((pr.get("head") or {}).get("repo") or {}).get("full_name", "")
                            if allow_branch_update and head_repository == repository and pr.get("mergeable") is True:
                                stage = "branch_update"
                                api.request(
                                    "PUT", f"{API}{prefix}/pulls/{number}/update-branch",
                                    {"expected_head_sha": head},
                                )
                                results.append({
                                    "repository": repository, "pull_request": number,
                                    "status": "base_update_requested",
                                })
                            else:
                                results.append({
                                    "repository": repository, "pull_request": number,
                                    "status": "waiting_for_current_base",
                                })
                            continue
                    if not is_merged and pr.get("mergeable") is False:
                        continue
                    existing = store.load().snapshot
                    if include_merged:
                        has_blocked_history = False
                        for prior in existing.tasks:
                            if (
                                prior.repository != repository
                                or prior.status not in (TaskStatus.BLOCKED, TaskStatus.FAILED)
                                or not prior.checkpoint
                            ):
                                continue
                            try:
                                prior_checkpoint = decode_review_checkpoint(prior.checkpoint)
                            except ValueError:
                                continue
                            if (
                                prior_checkpoint.repository == repository
                                and prior_checkpoint.pull_request == number
                            ):
                                has_blocked_history = True
                                break
                        if not has_blocked_history:
                            results.append({
                                "repository": repository, "pull_request": number,
                                "status": "no_blocked_history_to_reconcile",
                            })
                            continue
                    matching = []
                    for task in existing.tasks:
                        if task.status in (TaskStatus.AWAITING_REVIEW, TaskStatus.COMPLETED) and task.checkpoint:
                            try:
                                checkpoint = decode_review_checkpoint(task.checkpoint)
                            except ValueError:
                                continue
                            if checkpoint.repository == repository and checkpoint.pull_request == number:
                                matching.append(task)
                    if len(matching) > 1:
                        results.append({"repository": repository, "pull_request": number, "status": "ambiguous_existing_checkpoints"})
                        continue

                    # Register every eligible open PR for independent review as soon
                    # as its exact head/tree can be inspected. CI completion is
                    # deliberately NOT an intake prerequisite: the auditor can
                    # review while checks are queued/running/failed. The guarded
                    # merge gate independently requires a complete, successful
                    # exact-head check inventory and a base-bound workflow run.
                    # This prevents an open PR from disappearing from review
                    # automation merely because CI has not finished yet.

                    stage = "changed_file_inventory"
                    changed = api.pages(f"{prefix}/pulls/{number}/files?per_page=100")
                    paths = tuple(item.get("filename", "") for item in changed if isinstance(item.get("filename"), str))
                    if not paths or len(paths) != len(set(paths)):
                        results.append({"repository": repository, "pull_request": number, "status": "invalid_changed_file_inventory"})
                        continue
                    stage = "head_tree_snapshot"
                    tree = api.get(f"{prefix}/commits/{head}").get("commit", {}).get("tree", {}).get("sha", "")
                    if not isinstance(tree, str) or len(tree) != 40:
                        results.append({"repository": repository, "pull_request": number, "status": "missing_head_tree"})
                        continue
                    checkpoint = encode_review_checkpoint(ReviewCheckpoint(
                        repository=repository, pull_request=number,
                        tested_base_sha=base, tested_tree_sha=tree,
                        required_checks=tuple(policy.required_checks),
                        auditor_logins=tuple(policy.auditor_logins),
                    ))
                    task_id = f"external-pr-review-{name.lower()}-{number}"
                    task = Task(
                        task_id=task_id, repository=repository,
                        title=f"Independent review and guarded merge for PR #{number}",
                        priority=1,
                        work_items=(WorkItem(
                            item_id=f"review-pr-{number}",
                            title=f"Review exact GitHub PR snapshot #{number}",
                            paths=paths,
                            acceptance_criteria=(
                                "Review only the exact PR head and base recorded in the checkpoint",
                                "Require every configured check to pass on the exact PR head",
                                "Require an independent auditor approval on the exact PR head",
                                "Resolve all review threads before any merge",
                                "Never execute agent work or change production dispatch",
                            ),
                        ),),
                        acceptance_criteria=(
                            "This is a review-only ledger record created from live GitHub evidence",
                            "The exact PR head tree and base SHA must remain unchanged",
                            "The guarded merge gate is the only component permitted to merge",
                        ),
                        status=TaskStatus.AWAITING_REVIEW,
                        checkpoint=checkpoint,
                        role="evidence_review",
                        max_attempts=1,
                    )
                    stage = "ledger_registration"
                    _, registered, _ = mutate_snapshot(
                        store, lambda snapshot: _append_external_review_candidate(snapshot, task),
                    )
                    results.append({
                        "repository": repository, "pull_request": number,
                        "status": "registered_for_independent_review" if registered else "already_registered",
                        "task_id": task_id,
                    })
                except Exception as exc:
                    safe_reason = _safe_reconciliation_exception_reason(exc)
                    results.append({
                        "repository": repository, "pull_request": number,
                        "status": "registration_blocked",
                        "stage": stage,
                        "reason": safe_reason or type(exc).__name__,
                    })
        except Exception as exc:
            results.append({"repository": repository, "status": "repository_intake_blocked", "reason": type(exc).__name__})
    return results


def _has_exact_head_auditor_approval(
    read_api: GitHubAPI, repository: str, number: int, policy, *,
    merge_api: GitHubAPI | None = None,
    executor_login: str = "", publisher_logins: tuple[str, ...] = (),
) -> bool:
    """Return true only for a latest, independent, allowlisted approval on the live PR head.

    This avoids making an already-completed human auditor review depend on the
    availability of the model-review credential. execute_gate re-collects all
    evidence and remains the sole merge authority.
    """
    owner, name = repository.split("/", 1)
    pr = read_api.get(f"/repos/{owner}/{name}/pulls/{number}")
    head_sha = (pr.get("head") or {}).get("sha", "")
    if pr.get("state") != "open" or pr.get("draft") is True or pr.get("merged") is True:
        return False
    if not isinstance(head_sha, str) or len(head_sha) != 40:
        return False
    merge_profile = (merge_api or read_api).get("/user") or {}
    merge_login = merge_profile.get("login", "")
    excluded = {
        str((pr.get("user") or {}).get("login", "")).casefold(),
        executor_login.casefold(),
        str(merge_login).casefold(),
    }
    excluded.update(login.casefold() for login in publisher_logins if isinstance(login, str))
    reviews = read_api.pages(f"/repos/{owner}/{name}/pulls/{number}/reviews?per_page=100")
    latest = {}
    for review in reviews:
        login = str((review.get("user") or {}).get("login", "")).casefold()
        submitted = review.get("submitted_at") or ""
        if not login or not submitted:
            continue
        if login not in latest or submitted >= (latest[login].get("submitted_at") or ""):
            latest[login] = review
    trusted = {login.casefold() for login in policy.auditor_logins}
    return any(
        login in trusted and login not in excluded
        and review.get("state") == "APPROVED"
        and review.get("commit_id") == head_sha
        for login, review in latest.items()
    )


def _configure_publisher_identity(publisher_token: str, secondary_publisher_token: str = "") -> str:
    """Verify the active publisher identity, using backup only on rate limits."""
    if not isinstance(publisher_token, str) or not publisher_token.strip():
        raise RuntimeConfigurationError("A target-repository publisher credential is required")
    if secondary_publisher_token.strip():
        api = PublisherGitHubAPI(
            publisher_token, secondary_publisher_token,
            expected_primary_login=(os.environ.get("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN", "").strip() or "jacksonader003-ship-it"),
            expected_secondary_login=(os.environ.get("OPENFOOTY_EXPECTED_SECONDARY_PUBLISHER_LOGIN", "").strip() or "Cyber-Ghorst"),
        )
        login = api.verify_identity()
    else:
        profile = GitHubAPI(publisher_token).get("/user") or {}
        login = profile.get("login", "")
    if not isinstance(login, str) or not login.strip():
        raise RuntimeConfigurationError("Publisher credential identity is unavailable")
    expected = (
        (os.environ.get("OPENFOOTY_EXPECTED_SECONDARY_PUBLISHER_LOGIN", "").strip() or "Cyber-Ghorst").strip()
        if secondary_publisher_token.strip() and api.fallback_used
        else os.environ.get("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN", "").strip()
    )
    if expected and expected.casefold() != login.casefold():
        raise RuntimeConfigurationError("Publisher credential does not match the verified workflow identity")
    os.environ["OPENFOOTY_TASK_EXECUTOR_LOGIN"] = login
    return login


def _persist_github_cooldown_state(state_store, governor) -> str:
    """Compatibility wrapper for the shared cooldown persistence helper."""
    return persist_cooldown_state(state_store, governor)



def _run_guarded_merge_reconciliation(
    store,
    *,
    ledger_token: str,
    target_token: str,
    auditor_token: str,
    policy_path: Path,
    review_token: str = "",
    secondary_review_token: str = "",
    publisher_api: PublisherGitHubAPI | None = None,
    allow_merge: bool = True,
) -> list[dict[str, Any]]:
    """Audit exact PR heads; merge only when explicitly enabled by the caller."""
    if allow_merge and not target_token.strip():
        return [{"status": "skipped", "reason": "target_merge_credential_missing"}]
    if not review_token.strip() and publisher_api is None:
        return [{"status": "skipped", "reason": "publisher_evidence_credential_missing"}]
    # One request governor is shared across ledger, publisher, auditor, and
    # merge clients for this reconciliation cycle. Cooldowns are identity-scoped.
    governor = GitHubRequestGovernor()
    store.governor = governor
    store.identity_label = "ledger"
    cooldown_store = (
        GitHubContentsLedgerStore(
            token=ledger_token, path="state/github-api-cooldowns.json",
            governor=governor, identity_label="ledger",
        ) if isinstance(store, GitHubContentsLedgerStore) else None
    )
    cooldown_state_load = (
        restore_cooldowns(cooldown_store, governor)
        if cooldown_store is not None else "skipped_non_github_ledger_store"
    )
    if cooldown_state_load not in ("loaded", "skipped_non_github_ledger_store"):
        return [{
            "status": "blocked",
            "reason": "github_cooldown_state_unavailable",
            "cooldown_state": cooldown_state_load,
        }]
    if publisher_api is not None:
        publisher_api.governor = governor
    # Read-side evidence and review always use the publisher identity; the
    # dedicated merge credential is reserved for the final guarded PUT.
    review_api = publisher_api or PublisherGitHubAPI(
        review_token, secondary_review_token,
        expected_primary_login=(os.environ.get("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN", "").strip() or "jacksonader003-ship-it"),
        expected_secondary_login=(os.environ.get("OPENFOOTY_EXPECTED_SECONDARY_PUBLISHER_LOGIN", "").strip() or "Cyber-Ghorst"),
        governor=governor,
    )
    if not isinstance(review_api, PublisherGitHubAPI):
        raise RuntimeError("Publisher evidence client must enforce verified publisher identity and rate-limit-only failover")
    try:
        verified_login = review_api.active_login or review_api.verify_identity()
        os.environ["OPENFOOTY_TASK_EXECUTOR_LOGIN"] = verified_login
    except Exception:
        _persist_github_cooldown_state(cooldown_store, governor)
        raise
    try:
        snapshot = store.load().snapshot
    except Exception as exc:  # noqa: BLE001 - report only fixed API failure class
        state_status = _persist_github_cooldown_state(cooldown_store, governor)
        return [{
            "status": "blocked",
            "reason": f"ledger_read_{type(exc).__name__}",
            "cooldown_state": state_status,
        }]
    try:
        intake = _register_external_review_candidates(store, review_api, policy_path)
        snapshot = store.load().snapshot
    except Exception as exc:  # noqa: BLE001 - persist cooldowns after intake/read failures
        state_status = _persist_github_cooldown_state(cooldown_store, governor)
        return [{
            "status": "blocked",
            "reason": f"reconciliation_intake_{type(exc).__name__}",
            "cooldown_state": state_status,
        }]
    eligible_intake_statuses = {
        "registered_for_independent_review", "already_registered",
    }
    eligible_open_prs = {
        (item.get("repository"), item.get("pull_request"))
        for item in intake
        if item.get("status") in eligible_intake_statuses
        and isinstance(item.get("repository"), str)
        and isinstance(item.get("pull_request"), int)
        and not isinstance(item.get("pull_request"), bool)
    }
    try:
        snapshot, candidates = load_review_queue_with_retry(store, eligible_open_prs)
    except Exception as exc:  # noqa: BLE001 - keep ledger failures fail-closed
        decisions = [{"review_intake": item} for item in intake]
        decisions.append({"status": "blocked", "reason": f"review_queue_read_{type(exc).__name__}"})
        _persist_github_cooldown_state(cooldown_store, governor)
        return decisions
    decisions: list[dict[str, Any]] = [{"review_intake": item} for item in intake]
    decisions.append({
        "status": "review_queue_scan",
        "eligible_open_pr_count": len(eligible_open_prs),
        "ledger_candidate_count": len(candidates),
        "review_only": not allow_merge,
    })
    if eligible_open_prs and not candidates:
        decisions.append({
            "status": "blocked",
            "reason": "review_queue_invariant_violation",
            "eligible_open_pr_count": len(eligible_open_prs),
            "ledger_candidate_count": 0,
        })
    api = GitHubAPI(target_token or review_token, governor=governor, identity_label="merge")
    auditor_api = GitHubAPI(auditor_token, governor=governor, identity_label="auditor") if auditor_token.strip() else None
    expected_auditor = os.environ.get("OPENFOOTY_EXPECTED_AUDITOR_LOGIN", "").strip()
    publisher_logins = tuple(filter(None, (
        os.environ.get("OPENFOOTY_TASK_EXECUTOR_LOGIN", "").strip(),
        "jacksonader003-ship-it",
        "Cyber-Ghorst",
    )))
    for task in candidates:
        try:
            checkpoint = decode_review_checkpoint(task.checkpoint)
            policy = load_merge_policy(str(policy_path), checkpoint.repository)
            execute = allow_merge and policy.enabled is True and policy.dry_run is False

            # Ledger checkpoints can outlive their pull requests. Never ask for
            # reviews or attempt a merge on a PR that GitHub has already closed:
            # GitHub rejects reviewer requests on closed PRs with HTTP 403.
            live_pr = review_api.get(
                f"/repos/{checkpoint.repository.split('/', 1)[0]}/"
                f"{checkpoint.repository.split('/', 1)[1]}/pulls/{checkpoint.pull_request}"
            )
            if live_pr.get("merged") is True:
                decisions.append({
                    "task_id": task.task_id,
                    "repository": checkpoint.repository,
                    "pull_request": checkpoint.pull_request,
                    "status": "already_merged",
                    "merged": True,
                })
                continue
            if live_pr.get("state") != "open":
                decisions.append({
                    "task_id": task.task_id,
                    "repository": checkpoint.repository,
                    "pull_request": checkpoint.pull_request,
                    "status": "closed_without_merge",
                    "merged": False,
                    "reason": "pull_request_closed_without_merge",
                })
                continue

            live_base_info = live_pr.get("base") or {}
            if live_pr.get("draft") is True:
                decisions.append({
                    "task_id": task.task_id,
                    "repository": checkpoint.repository,
                    "pull_request": checkpoint.pull_request,
                    "status": "draft_not_reviewable",
                    "merged": False,
                })
                continue
            allowed_base_branches = getattr(policy, "allowed_base_branches", ("main",))
            if live_base_info.get("ref") not in allowed_base_branches:
                decisions.append({
                    "task_id": task.task_id,
                    "repository": checkpoint.repository,
                    "pull_request": checkpoint.pull_request,
                    "status": "waiting_for_allowed_base_branch",
                    "base_branch": str(live_base_info.get("ref", ""))[:120],
                    "merged": False,
                })
                continue
            if live_base_info.get("ref") == "main":
                live_main_sha = (
                    review_api.get(
                        f"/repos/{checkpoint.repository.split('/', 1)[0]}/"
                        f"{checkpoint.repository.split('/', 1)[1]}/branches/main"
                    ).get("commit") or {}
                ).get("sha", "")
                base_sha = live_base_info.get("sha", "")
                head_sha = (live_pr.get("head") or {}).get("sha", "")
                if (
                    isinstance(live_main_sha, str) and len(live_main_sha) == 40
                    and isinstance(base_sha, str) and len(base_sha) == 40
                    and isinstance(head_sha, str) and len(head_sha) == 40
                    and base_sha != live_main_sha
                ):
                    superseded = _close_pr_when_changes_are_already_on_main(
                        review_api,
                        f"/repos/{checkpoint.repository.split('/', 1)[0]}/"
                        f"{checkpoint.repository.split('/', 1)[1]}",
                        checkpoint.pull_request,
                        head_sha,
                        base_sha,
                        live_main_sha,
                    )
                    if superseded is not None:
                        decisions.append({
                            "task_id": task.task_id,
                            "repository": checkpoint.repository,
                            "pull_request": checkpoint.pull_request,
                            **superseded,
                        })
                        continue

            audit_result = None
            if _has_exact_head_auditor_approval(
                review_api, checkpoint.repository, checkpoint.pull_request, policy,
                merge_api=review_api,
                executor_login=os.environ.get("OPENFOOTY_TASK_EXECUTOR_LOGIN", ""),
                publisher_logins=publisher_logins,
            ):
                audit_result = {"status": "existing_exact_head_approval_only", "decision": "approved"}
            elif allow_merge:
                # Merge reconciliation is deliberately read-only with respect to
                # independent reviews. It must never launch a second model review:
                # the review-only dispatcher owns that operation. Without a fresh
                # exact-head approval, leave the PR pending for that dispatcher.
                audit_result = {
                    "status": "waiting_for_exact_head_auditor_approval",
                    "decision": "pending",
                }
            elif auditor_api is not None:
                # Review-only dispatch owns new independent reviews. It must run
                # regardless of merge policy because this mode never merges.
                audit_result = audit_and_submit_review(
                    review_api, auditor_api, checkpoint.repository, checkpoint.pull_request,
                    policy, expected_auditor_login=expected_auditor,
                    executor_login=os.environ.get("OPENFOOTY_TASK_EXECUTOR_LOGIN", ""),
                    publisher_logins=publisher_logins,
                )
            else:
                audit_result = {"status": "auditor_credential_unavailable"}
            if audit_result.get("status") == "auditor_credential_unavailable":
                decisions.append({
                    "task_id": task.task_id, "repository": checkpoint.repository,
                    "pull_request": checkpoint.pull_request, "status": "blocked",
                    "reason": "auditor_credential_unavailable", "merged": False,
                    "autonomous_review": audit_result,
                })
                continue
            if audit_result.get("decision") == "pending":
                decisions.append({
                    "task_id": task.task_id, "repository": checkpoint.repository,
                    "pull_request": checkpoint.pull_request,
                    "status": "waiting_for_exact_head_auditor_approval",
                    "merged": False, "merge_attempted": False,
                    "autonomous_review": audit_result,
                })
                continue
            if audit_result.get("decision") in {"changes_requested", "request_changes"}:
                decisions.append({
                    "task_id": task.task_id,
                    "repository": checkpoint.repository,
                    "pull_request": checkpoint.pull_request,
                    "status": "changes_requested_waiting_for_repair",
                    "merged": False,
                    "autonomous_review": audit_result,
                })
                continue
            if not allow_merge:
                decisions.append({
                    "task_id": task.task_id, "repository": checkpoint.repository,
                    "pull_request": checkpoint.pull_request,
                    "status": "review_submitted" if audit_result.get("status") == "submitted" else "review_already_present",
                    "merged": False, "autonomous_review": audit_result,
                    "merge_attempted": False,
                })
                continue
            result = execute_gate(
                api, checkpoint.repository, checkpoint.pull_request, policy,
                execute=execute, ledger_token=ledger_token,
                evidence_api=review_api, review_api=review_api,
            )
            decision = result["decision"]["decision"]
            decisions.append({
                "task_id": task.task_id,
                "repository": checkpoint.repository,
                "pull_request": checkpoint.pull_request,
                "eligible": bool(decision.get("eligible")),
                "merged": bool(result.get("merged")),
                "autonomous_review": audit_result,
                "audit_id": str(decision.get("audit_id", "")),
                "reasons": list(decision.get("reasons", ())),
            })
        except Exception as exc:  # noqa: BLE001 - never expose raw API/provider payloads
            # Auditor and checkpoint validators use fixed machine-readable error
            # codes. Preserve only that constrained form so credential/config
            # failures can be repaired without leaking provider or API content.
            detail = str(exc).strip()
            if "rate_limited" in detail:
                safe_code = "github_api_rate_limited"
            elif detail == "publisher_rate_limit_fallback_unavailable":
                safe_code = "publisher_rate_limit_fallback_unavailable"
            else:
                safe_code = (
                    detail if 1 <= len(detail) <= 80
                    and all(char.islower() or char.isdigit() or char == "_" for char in detail)
                    else ""
                )
            if _is_transient_auditor_failure(detail):
                # A model outage is not an approval and cannot reach the merge
                # gate. Record it as deferred, not a hard failure: the next
                # scheduled reconciliation cycle will retry the still-open PR.
                decisions.append({
                    "task_id": task.task_id,
                    "status": "deferred",
                    "reason": "auditor_provider_temporarily_unavailable",
                    "reason_code": "auditor_transient_retry_next_cycle",
                    "retry_on_next_cycle": True,
                    "merged": False,
                })
            else:
                decisions.append({
                    "task_id": task.task_id,
                    "status": "blocked",
                    "reason": f"merge_gate_{type(exc).__name__}",
                    **({"reason_code": safe_code} if safe_code else {}),
                })
            # Once the shared request governor defers work, stop this cycle.
            # Repeated attempts cannot succeed until the next cycle and only
            # produce misleading per-PR failures.
            if detail.startswith((
                "github_api_request_budget_",
                "github_api_identity_request_budget_",
            )):
                break
    decisions.append({
        "status": "github_cooldown_state",
        "load": cooldown_state_load,
        "persist": _persist_github_cooldown_state(cooldown_store, governor),
    })
    decisions.append({"status": "github_request_governor", "metrics": governor.snapshot()})
    return decisions


def main(argv: list[str] | None = None) -> int:
    # Provider diagnostics contain only fixed, non-content metadata. Enable INFO
    # output in the controlled CLI so those diagnostics reach workflow logs.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments in (["--reconcile-merges-only"], ["--review-open-prs-only"]):
        review_only = arguments == ["--review-open-prs-only"]
        ledger_token = os.environ.get("GITHUB_TOKEN", "").strip()
        merge_token = os.environ.get("OPENFOOTY_MERGE_TOKEN", "").strip()
        auditor_token = os.environ.get("OPENFOOTY_AUDITOR_TOKEN", "").strip()
        publisher_token = os.environ.get("TARGET_REPOSITORY_PUBLISHER_TOKEN", "").strip()
        secondary_publisher_token = os.environ.get("CYBER_GHORST_PUBLISHER_TOKEN", "").strip()
        if not ledger_token or (not review_only and not merge_token) or not publisher_token:
            print(json.dumps({"ok": False, "error": "central_ledger_and_publisher_credentials_required" if review_only else "central_ledger_merge_and_publisher_credentials_required"}))
            return 2
        configured = [ledger_token, publisher_token]
        if merge_token and not review_only:
            configured.append(merge_token)
        if secondary_publisher_token:
            configured.append(secondary_publisher_token)
        if auditor_token:
            configured.append(auditor_token)
        if len(configured) != len(set(configured)):
            print(json.dumps({"ok": False, "error": "ledger_merge_publisher_and_optional_auditor_credentials_must_be_distinct"}))
            return 2
        try:
            configured_login = os.environ.get("OPENFOOTY_TASK_EXECUTOR_LOGIN", "").strip()
            allowed_publisher_logins = {
                (os.environ.get("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN", "").strip() or "jacksonader003-ship-it").casefold(),
                (os.environ.get("OPENFOOTY_EXPECTED_SECONDARY_PUBLISHER_LOGIN", "").strip() or "Cyber-Ghorst").casefold(),
            }
            if configured_login and configured_login.casefold() not in allowed_publisher_logins:
                print(json.dumps({"ok": False, "error": "configured_executor_login_is_not_an_allowlisted_publisher"}))
                return 2
            publisher_api = None
            store = GitHubContentsLedgerStore(token=ledger_token)
            decisions = _run_guarded_merge_reconciliation(
                store, ledger_token=ledger_token, target_token=merge_token or publisher_token,
                auditor_token=auditor_token, review_token=publisher_token,
                secondary_review_token=secondary_publisher_token, publisher_api=publisher_api,
                policy_path=Path(__file__).resolve().parents[2] / "config" / "merge_policy.json",
                allow_merge=not review_only,
            )
            reconciliation_failed = any(
                item.get("status") == "blocked"
                or item.get("status") in {
                    "registration_blocked", "repository_intake_blocked",
                    "changes_requested_waiting_for_repair",
                }
                or (
                    isinstance(item.get("review_intake"), dict)
                    and item["review_intake"].get("status") in {
                        "registration_blocked", "repository_intake_blocked",
                    }
                )
                for item in decisions
            )
            print(json.dumps({
                "ok": not reconciliation_failed,
                "mode": "open_pr_review_only" if review_only else "merge_reconciliation_only",
                "executor_identity_verified": True,
                "merge_decisions": decisions,
            }, sort_keys=True))
            return 1 if reconciliation_failed else 0
        except Exception as exc:  # noqa: BLE001 - emit only safe exception class
            print(json.dumps({"ok": False, "error": f"merge_reconciliation_failed_{type(exc).__name__}"}))
            return 1
    if arguments == ["--reconcile-reviews-only"]:
        ledger_token = os.environ.get("GITHUB_TOKEN", "").strip()
        read_token = os.environ.get("TARGET_REPOSITORY_READ_TOKEN", "").strip()
        policy_raw = os.environ.get("OPENFOOTY_RUNTIME_POLICY_JSON", "").strip()
        if not ledger_token or not read_token or not policy_raw:
            print(json.dumps({"ok": False, "error": "ledger_read_and_runtime_policy_required"}))
            return 2
        if ledger_token == read_token:
            print(json.dumps({"ok": False, "error": "ledger_and_read_credentials_must_be_distinct"}))
            return 2
        try:
            policy = load_runtime_policy(policy_raw)
            # Review-only repositories are deliberately separate from execution
            # profiles. Their evidence can settle existing review ledger records,
            # but they cannot be dispatched or included in repair execution.
            repositories = tuple(sorted(set(policy["repositories"]) | REVIEW_ONLY_REPOSITORIES))
            store = GitHubContentsLedgerStore(token=ledger_token)
            review_api = GitHubAPI(read_token)
            policy_path = Path(__file__).resolve().parents[2] / "config" / "merge_policy.json"
            intake = _register_external_review_candidates(
                store, review_api, policy_path,
                include_merged=True, allow_branch_update=False,
            )
            evidence_reader = GitHubCompletionEvidenceReader(read_token)
            result = reconcile_review_once(store, evidence_reader, repositories=repositories)
            print(json.dumps({
                "ok": True, "mode": "auditor_review_reconciliation_only",
                "intake": intake,
                "repositories_scanned": list(repositories),
                "completed": list(result.completed_task_ids),
                "pending": list(result.pending_task_ids),
                "blocked": list(result.blocked_task_ids),
                "repair_tasks_queued": list(result.repair_task_ids),
                "provider_calls_made": False,
                "task_execution_started": False,
            }, sort_keys=True))
            return 0
        except Exception as exc:  # noqa: BLE001 - emit only safe exception class
            print(json.dumps({"ok": False, "error": f"review_reconciliation_failed_{type(exc).__name__}"}))
            return 1
    if arguments == ["--reconcile-sandbox-reviews-only"]:
        ledger_token = os.environ.get("GITHUB_TOKEN", "").strip()
        read_token = os.environ.get("TARGET_REPOSITORY_READ_TOKEN", "").strip()
        policy_raw = os.environ.get("OPENFOOTY_RUNTIME_POLICY_JSON", "").strip()
        if not policy_raw:
            policy_path = Path(__file__).resolve().parents[2] / "config" / "runtime_policy.json"
            try:
                policy_raw = policy_path.read_text(encoding="utf-8")
            except OSError:
                policy_raw = ""
        if not ledger_token or not read_token or not policy_raw:
            print(json.dumps({"ok": False, "error": "ledger_read_and_runtime_policy_required"}))
            return 2
        try:
            policy = require_sandbox_only_policy(load_runtime_policy(policy_raw))
            store = GitHubContentsLedgerStore(token=ledger_token)
            evidence_reader = GitHubCompletionEvidenceReader(read_token)
            result = reconcile_review_once(
                store, evidence_reader, repositories=(SANDBOX_PROFILE.repository,),
            )
            print(json.dumps({
                "ok": True, "mode": "sandbox_review_reconciliation_only",
                "completed": list(result.completed_task_ids),
                "pending": list(result.pending_task_ids),
                "blocked": list(result.blocked_task_ids),
                "repair_tasks_queued": list(result.repair_task_ids),
            }, sort_keys=True))
            return 0
        except Exception as exc:  # noqa: BLE001 - emit only safe exception class
            print(json.dumps({"ok": False, "error": f"sandbox_review_reconciliation_failed_{type(exc).__name__}"}))
            return 1
    if arguments == ["--check-queued"]:
        token = os.environ.get("GITHUB_TOKEN", "")
        try:
            store = GitHubContentsLedgerStore(token=token)
            version = store.load()
            snapshot = recover_expired_claims(
                version.snapshot, datetime.now(timezone.utc),
            )
            completed = {
                task.task_id for task in snapshot.tasks
                if task.status is TaskStatus.COMPLETED
            }
            sandbox_tasks = tuple(
                task for task in snapshot.tasks
                if task.repository == SANDBOX_PROFILE.repository
            )
            ready = select_ready_tasks(
                sandbox_tasks, completed_ids=completed, max_concurrent=1,
            )
            needs_executor = bool(ready)
            count = len(ready)
        except Exception as exc:  # noqa: BLE001 - emit only safe exception class
            print(json.dumps({
                "ok": False, "error": f"queue_check_failed_{type(exc).__name__}",
            }, sort_keys=True))
            return 1
        print(json.dumps({
            "ok": True, "needs_executor": needs_executor, "ready_count": count,
        }, sort_keys=True))
        output_path = os.environ.get("GITHUB_OUTPUT")
        if output_path:
            with open(output_path, "a", encoding="utf-8") as stream:
                stream.write(f"needs_executor={'true' if needs_executor else 'false'}\n")
                stream.write(f"ready_count={count}\n")
        return 0
    if arguments == ["--check-repairs-queued"]:
        token = os.environ.get("GITHUB_TOKEN", "")
        try:
            store = GitHubContentsLedgerStore(token=token)
            version = store.load()
            snapshot = recover_expired_claims(version.snapshot, datetime.now(timezone.utc))
            completed = {
                task.task_id for task in snapshot.tasks
                if task.status is TaskStatus.COMPLETED
            }
            repair_tasks = tuple(
                task for task in snapshot.tasks
                if task.repair_of is not None
                and task.repository == SANDBOX_PROFILE.repository
            )
            ready = select_ready_tasks(
                repair_tasks, completed_ids=completed, max_concurrent=1,
            )
            print(json.dumps({
                "ok": True, "needs_executor": bool(ready), "ready_count": len(ready),
                "repair_only": True,
            }, sort_keys=True))
            output_path = os.environ.get("GITHUB_OUTPUT")
            if output_path:
                with open(output_path, "a", encoding="utf-8") as stream:
                    stream.write(f"needs_executor={'true' if ready else 'false'}\n")
                    stream.write(f"ready_count={len(ready)}\n")
            return 0
        except Exception as exc:  # noqa: BLE001 - emit only safe exception class
            print(json.dumps({"ok": False, "error": f"repair_queue_check_failed_{type(exc).__name__}"}))
            return 1
    review_repairs_only = arguments == ["--review-repairs-only"]
    if arguments and not review_repairs_only:
        print(json.dumps({"ok": False, "error": "unsupported_arguments"}))
        return 2
    read_token = os.environ.get("TARGET_REPOSITORY_READ_TOKEN", "")
    publisher_token = os.environ.get("TARGET_REPOSITORY_PUBLISHER_TOKEN", "")
    secondary_publisher_token = os.environ.get("CYBER_GHORST_PUBLISHER_TOKEN", "").strip()
    merge_token = os.environ.get("OPENFOOTY_MERGE_TOKEN", "").strip()
    auditor_token = os.environ.get("OPENFOOTY_AUDITOR_TOKEN", "").strip()
    github_token = os.environ.get("GITHUB_TOKEN", "")
    policy_raw = os.environ.get("OPENFOOTY_RUNTIME_POLICY_JSON", "").strip()
    if not policy_raw and not review_repairs_only:
        policy_path = Path(__file__).resolve().parents[2] / "config" / "runtime_policy.json"
        try:
            policy_raw = policy_path.read_text(encoding="utf-8")
        except OSError:
            policy_raw = ""
    if review_repairs_only and not policy_raw:
        print(json.dumps({"ok": False, "error": "owner_controlled_runtime_policy_required_for_review_repair_dispatch"}))
        return 2
    image = os.environ.get("OPENFOOTY_EXECUTOR_IMAGE", "openfooty-agent-executor:runtime")
    run_id = os.environ.get("GITHUB_RUN_ID", "manual-coordinator-cycle")
    worker_id = os.environ.get("OPENFOOTY_WORKER_ID", "1").strip() or "1"
    owner = f"{run_id}-worker-{worker_id}"
    if not read_token or not github_token or not publisher_token:
        print(json.dumps({"ok": False, "error": "required_read_ledger_and_publisher_credentials_missing"}))
        return 2
    configured_credentials = [
        token for token in (
            read_token, github_token, publisher_token,
            secondary_publisher_token, merge_token, auditor_token,
        ) if token
    ]
    if len(configured_credentials) != len(set(configured_credentials)):
        print(json.dumps({"ok": False, "error": "read_ledger_publish_and_merge_credentials_must_be_distinct"}))
        return 2
    try:
        # The publisher identity must be known before audit exclusions are
        # computed. Never let a merge token stand in for the executor identity.
        _configure_publisher_identity(publisher_token, secondary_publisher_token)
        runtime_policy = require_sandbox_only_policy(load_runtime_policy(policy_raw))
        store = GitHubContentsLedgerStore(token=github_token)
        evidence_reader = GitHubCompletionEvidenceReader(read_token)
        reconnaissance_reports: dict[str, Any] = {}
        executor = ProductionExecutor(
            read_token=read_token, publisher_token=publisher_token,
            runtime_policy=policy_raw, image=image,
            reconnaissance_reports=reconnaissance_reports,
        )
        def reconnaissance(task):
            with tempfile.TemporaryDirectory(prefix="openfooty-agent-recon-") as temp:
                checkout = Path(temp) / "checkout"
                scan_ref = task.repair_branch if task.repair_pull_request is not None else "main"
                scanned_sha = _git_checkout(
                    task.repository, read_token, checkout, ref=scan_ref,
                )
                if task.repair_pull_request is not None and scanned_sha != task.repair_head_sha:
                    raise RepositoryCheckoutError(
                        "Reviewed PR branch moved before repair reconnaissance completed",
                    )
                report = scan_repository(checkout)
                reconnaissance_reports[task.task_id] = report
                return report
        cycles = []
        for cycle_number in range(1, 6):
            result = run_cycle(
                store, executor, evidence_reader, reconnaissance,
                owner=owner, now=datetime.now(timezone.utc),
                lease_seconds=1800, heartbeat_interval_seconds=300,
                repair_only=review_repairs_only,
                review_repositories=tuple(sorted(runtime_policy["repositories"])),
                execution_repositories=(SANDBOX_PROFILE.repository,),
            )
            # Repair-only cycles must not intake, audit, or merge unrelated PRs.
            # Normal merge reconciliation remains in the standard coordinator cycle.
            merge_decisions = [] if review_repairs_only else _run_guarded_merge_reconciliation(
                store, ledger_token=github_token, target_token=merge_token,
                auditor_token=auditor_token, review_token=publisher_token,
                secondary_review_token=secondary_publisher_token,
                policy_path=Path(__file__).resolve().parents[2] / "config" / "merge_policy.json",
            )
            cycles.append({
                "cycle": cycle_number,
                "merge_decisions": merge_decisions,
                "review_completed": list(result.review.completed_task_ids),
                "review_pending": list(result.review.pending_task_ids),
                "review_blocked": list(result.review.blocked_task_ids),
                "repair_tasks_queued": list(result.review.repair_task_ids),
                "reconnaissance_task": result.reconnaissance.task_id,
                "dispatch_status": result.dispatch.status,
                "dispatch_task": result.dispatch.task_id,
                "detail": result.dispatch.detail[:300],
            })
            if result.dispatch.status == "lease_lost":
                raise RuntimeError("task_lease_lost")
            if result.dispatch.status == "ledger_conflict":
                continue
            if result.dispatch.status == "idle" and result.reconnaissance.task_id is not None:
                # Another worker may have claimed the scanned task while this
                # worker was scanning; continue so we can scan the next ready task.
                continue
            if result.dispatch.status == "idle" or result.dispatch.task_id is None:
                break
    except Exception as exc:  # noqa: BLE001 - emit only safe exception class
        print(json.dumps({
            "ok": False, "error": f"coordinator_cycle_failed_{type(exc).__name__}",
        }, sort_keys=True))
        return 1
    attempted_task_ids = list(dict.fromkeys(
        item["dispatch_task"] for item in cycles if item["dispatch_task"]
    ))
    reviewed_task_ids = list(dict.fromkeys(
        task_id for item in cycles
        for task_id in item["review_completed"] + item["review_pending"]
    ))
    try:
        final_snapshot = store.load().snapshot
        task_outcome = _summarize_coordinator_outcome(final_snapshot, cycles, attempted_task_ids)
    except Exception as exc:  # noqa: BLE001 - report only the safe exception class
        print(json.dumps({
            "ok": False, "task_outcome": "ledger_read_failed",
            "error": f"final_ledger_read_failed_{type(exc).__name__}",
            "cycles_run": len(cycles), "cycles": cycles,
            "tasks_published_or_attempted": attempted_task_ids,
        }, sort_keys=True))
        return 1

    successful_cycle = task_outcome in {"idle", "awaiting_review", "completed"}
    print(json.dumps({
        "ok": successful_cycle,
        "orchestration_completed": True,
        "task_outcome": task_outcome,
        "task_completed": task_outcome == "completed",
        "cycles_run": len(cycles),
        "cycles": cycles,
        "tasks_published_or_attempted": attempted_task_ids,
        "tasks_reconciled": reviewed_task_ids,
    }, sort_keys=True))
    return 0 if successful_cycle else 1


if __name__ == "__main__":
    raise SystemExit(main())
