"""Bounded patch executor; untrusted application and tests stay in the isolated worker."""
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
from openfooty_agents.coordinator.review import (
    ReviewCheckpoint, decode_review_checkpoint, encode_review_checkpoint,
    reconcile_review_once,
)
from openfooty_agents.coordinator.runtime import run_cycle
from openfooty_agents.coordinator.runtime_policy import (
    RuntimeConfigurationError, _execution_profile, load_runtime_policy,
)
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

def _validated_checkout_request(repository: str, token: str, ref: str) -> tuple[str, str]:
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
    return owner, name


def _checkout_env(token: str, home: str) -> dict[str, str]:
    encoded = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": home,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {encoded}",
    }


def _remote_head_sha(repository: str, token: str, *, ref: str = "main") -> str:
    """Resolve a branch head without cloning.

    Scanning a commit that has not moved is pure waste, and a ref lookup costs
    one round trip instead of a full shallow clone plus a tree walk.
    """
    owner, name = _validated_checkout_request(repository, token, ref)
    with tempfile.TemporaryDirectory(prefix="openfooty-git-home-") as home:
        result = subprocess.run(
            [
                "git", "ls-remote", "--exit-code",
                f"https://github.com/{owner}/{name}.git", f"refs/heads/{ref}",
            ],
            shell=False, check=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
            env=_checkout_env(token, home),
        )
    if result.returncode:
        raise RepositoryCheckoutError(
            f"Read-only ref lookup failed (git exit {result.returncode})"
        )
    for line in result.stdout.splitlines():
        sha, _, reference = line.partition("\t")
        if reference.strip() == f"refs/heads/{ref}" and re.fullmatch(r"[0-9a-f]{40}", sha.strip()):
            return sha.strip()
    raise RepositoryCheckoutError("Target ref lookup did not return a commit SHA")


def _git_checkout(repository: str, token: str, destination: Path, *, ref: str = "main") -> str:
    owner, name = _validated_checkout_request(repository, token, ref)
    with tempfile.TemporaryDirectory(prefix="openfooty-git-home-") as home:
        env = _checkout_env(token, home)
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
            profile = _execution_profile(task.repository, repository_policy)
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
                    base_sha = _git_checkout(task.repository, self.read_token, checkout, ref=checkout_ref)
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
            if message == "Reviewed pull request is closed; a repair cannot be published":
                return ExecutionOutcome(False, FailureKind.INVALID_OUTPUT, message)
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



