"""Owner-controlled runtime policy parsing and execution-target selection."""
from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping

from openfooty_agents.coordinator.acceptance import (
    AcceptanceContractError, load_acceptance_contracts,
)
from openfooty_agents.contracts.role_contract import is_allowed_repository, is_review_only_repository
from openfooty_agents.policies.access_policy import (
    ACTIONS_PROFILE, APP_PROFILE, ENGINE_PROFILE, SANDBOX_PROFILE, RepositoryAccessProfile,
)


class RuntimeConfigurationError(ValueError):
    """Missing or invalid owner-controlled production runtime configuration."""


def load_runtime_policy(raw: str) -> dict[str, Any]:
    """Parse owner-maintained policy; no task or model text can set test commands."""
    try:
        payload = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        raise RuntimeConfigurationError("Runtime policy must be valid JSON") from None
    if (
        not isinstance(payload, dict)
        or not {"trusted_submitter_logins", "auditor_logins", "repositories"}.issubset(payload)
        or set(payload) - {
            "trusted_submitter_logins", "auditor_logins", "repositories",
            "execution_targets", "max_dispatch_per_cycle", "max_parallel_audits",
            "max_parallel_reviews",
        }
    ):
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
    if any(not is_allowed_repository(repository) for repository in repositories):
        raise RuntimeConfigurationError("Runtime policy includes an unapproved repository")
    if any(is_review_only_repository(repository) for repository in repositories):
        raise RuntimeConfigurationError("Runtime policy assigns an execution profile to a review-only repository")
    for repository, policy in repositories.items():
        if not isinstance(policy, dict) or set(policy) - {
            "required_checks", "trusted_test_commands", "command_timeout_seconds",
            "owner_signoff_required", "owner_logins", "allowed_paths",
            "acceptance_contracts",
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
        allowed_paths = policy.get("allowed_paths")
        if allowed_paths is not None and (
            not isinstance(allowed_paths, list) or not allowed_paths
            or any(not _is_safe_relative_path(item) for item in allowed_paths)
            or len(allowed_paths) != len(set(allowed_paths))
        ):
            raise RuntimeConfigurationError(f"Allowed paths are invalid for {repository}")
        if "acceptance_contracts" in policy:
            # A declared contract is policy, so a malformed one stops the run
            # instead of silently dropping the check it was meant to enforce.
            try:
                contracts = load_acceptance_contracts(policy)
            except AcceptanceContractError as exc:
                raise RuntimeConfigurationError(
                    f"Acceptance contract is invalid for {repository}: {exc}",
                ) from None
            for contract in contracts.values():
                outside = sorted(set(contract.target_paths) - set(allowed_paths or ()))
                if outside:
                    raise RuntimeConfigurationError(
                        f"Acceptance contract for {repository} targets a path outside allowed_paths: {outside}",
                    )

    if "execution_targets" in payload:
        targets = payload["execution_targets"]
    elif len(repositories) == 1:
        targets = list(repositories)
    else:
        # Fail closed: a policy that names several repositories must also name
        # which of them may execute.
        raise RuntimeConfigurationError(
            "A multi-repository policy must name execution_targets",
        )
    if (
        not isinstance(targets, list) or not targets
        or any(not isinstance(item, str) or not item.strip() for item in targets)
        or len(targets) != len(set(targets))
    ):
        raise RuntimeConfigurationError("Execution targets must be a unique non-empty list")
    if set(targets) - set(repositories):
        raise RuntimeConfigurationError("Execution targets need a reviewed repository policy")
    if any(not is_allowed_repository(target) for target in targets):
        raise RuntimeConfigurationError("Execution targets must be approved repositories")
    if any(is_review_only_repository(target) for target in targets):
        raise RuntimeConfigurationError("Review-only repositories cannot be execution targets")
    payload["execution_targets"] = list(targets)
    max_dispatch = payload.get("max_dispatch_per_cycle", 1)
    if (
        isinstance(max_dispatch, bool)
        or not isinstance(max_dispatch, int)
        or not 1 <= max_dispatch <= 3
    ):
        raise RuntimeConfigurationError(
            "max_dispatch_per_cycle must be an integer between 1 and 3",
        )
    payload["max_dispatch_per_cycle"] = max_dispatch
    max_parallel = payload.get("max_parallel_audits", 1)
    if (
        isinstance(max_parallel, bool)
        or not isinstance(max_parallel, int)
        or not 1 <= max_parallel <= 3
    ):
        raise RuntimeConfigurationError(
            "max_parallel_audits must be an integer between 1 and 3",
        )
    payload["max_parallel_audits"] = max_parallel
    max_reviews = payload.get("max_parallel_reviews", 1)
    if (
        isinstance(max_reviews, bool)
        or not isinstance(max_reviews, int)
        or not 1 <= max_reviews <= 3
    ):
        raise RuntimeConfigurationError(
            "max_parallel_reviews must be an integer between 1 and 3",
        )
    payload["max_parallel_reviews"] = max_reviews
    return payload


def _is_safe_relative_path(path: str) -> bool:
    if not isinstance(path, str) or not path or len(path) > 240:
        return False
    if path.startswith(("/", "\\")) or "\\" in path:
        return False
    return all(part not in {"", ".", ".."} for part in path.split("/"))


def execution_targets(policy: Mapping[str, Any]) -> tuple[str, ...]:
    """Return the owner-selected execution targets validated by load_runtime_policy."""
    targets = policy.get("execution_targets") if isinstance(policy, Mapping) else None
    if not isinstance(targets, list) or not targets:
        return (SANDBOX_PROFILE.repository,)
    return tuple(targets)


_KNOWN_PROFILES = {
    APP_PROFILE.repository: APP_PROFILE,
    ENGINE_PROFILE.repository: ENGINE_PROFILE,
    SANDBOX_PROFILE.repository: SANDBOX_PROFILE,
    ACTIONS_PROFILE.repository: ACTIONS_PROFILE,
}


def _execution_profile(
    repository: str, policy: Mapping[str, Any],
) -> RepositoryAccessProfile | None:
    """Build the path policy from owner data, falling back to the reviewed profile."""
    known = _KNOWN_PROFILES.get(repository)
    allowed_paths = policy.get("allowed_paths")
    if allowed_paths is None:
        return known
    if known is None:
        return RepositoryAccessProfile(
            key=repository, repository=repository,
            owner_signoff_paths=frozenset(), allowed_cloud_agent_paths=frozenset(),
            allowed_paths=frozenset(allowed_paths),
        )
    return replace(known, allowed_paths=frozenset(allowed_paths))


def _load_operator_policy() -> dict[str, Any]:
    raw = os.environ.get("OPENFOOTY_RUNTIME_POLICY_JSON", "").strip()
    if not raw:
        path = Path(__file__).resolve().parents[2] / "config" / "runtime_policy.json"
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            raise RuntimeConfigurationError("Runtime policy is not configured") from None
    return load_runtime_policy(raw)
