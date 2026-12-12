"""Owner-controlled runtime policy parsing and sandbox-only execution gate."""
from __future__ import annotations

import json
from typing import Any

from openfooty_agents.contracts.role_contract import ALLOWED_REPOSITORIES, REVIEW_ONLY_REPOSITORIES
from openfooty_agents.policies.access_policy import SANDBOX_PROFILE


class RuntimeConfigurationError(ValueError):
    """Missing or invalid owner-controlled production runtime configuration."""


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
