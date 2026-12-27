"""Repository authorisation registry: who may be touched, and how far.

One file decides repository scope, so adding or revoking a repository is a
configuration diff rather than a code change. The registry is matched in order,
the first matching entry wins, and an unmatched repository is denied.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
import re
from typing import Any, Iterator

ACCESS_EXECUTE = "execute"
ACCESS_REVIEW_ONLY = "review_only"
ACCESS_INSPECT = "inspect"
ACCESS_DENIED = "denied"

# Ordered from most to least authority; audit output and callers may rely on it.
ACCESS_LEVELS = (ACCESS_EXECUTE, ACCESS_REVIEW_ONLY, ACCESS_INSPECT, ACCESS_DENIED)
GRANTABLE = frozenset({ACCESS_EXECUTE, ACCESS_REVIEW_ONLY, ACCESS_INSPECT, ACCESS_DENIED})

DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parents[2] / "config" / "repositories.json"

_OWNER_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}\Z")
_REPOSITORY_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")


class RepositoryRegistryError(ValueError):
    """The registry could not be read or does not describe a valid grant list."""


@dataclass(frozen=True)
class RepositoryGrant:
    """One registry entry: a pattern, the access it grants, and why."""

    pattern: str
    access: str
    reason: str = ""

    @property
    def owner(self) -> str:
        return self.pattern.partition("/")[0].casefold()

    @property
    def is_wildcard(self) -> bool:
        return self.pattern.endswith("/*")


def split_repository(repository: str) -> tuple[str, str] | None:
    """Return (owner, name) for a well-formed `owner/name`, else None."""
    if not isinstance(repository, str):
        return None
    owner, separator, name = repository.partition("/")
    if (
        not separator or not owner or not name or "/" in name
        or _OWNER_PART.fullmatch(owner) is None
        or _REPOSITORY_PART.fullmatch(name) is None
        or name in {".", ".."}
    ):
        return None
    return owner, name


def is_valid_repository_name(repository: str) -> bool:
    return split_repository(repository) is not None


@dataclass(frozen=True)
class RepositoryRegistry:
    """An ordered list of grants read from one file."""

    version: str
    grants: tuple[RepositoryGrant, ...]
    path: str = ""

    @classmethod
    def from_payload(cls, payload: Any, *, path: str = "") -> "RepositoryRegistry":
        if not isinstance(payload, dict):
            raise RepositoryRegistryError("registry must be a JSON object")
        version = payload.get("version")
        if not isinstance(version, str) or not version.strip():
            raise RepositoryRegistryError("registry needs a version string")
        raw_grants = payload.get("grants")
        if not isinstance(raw_grants, list) or not raw_grants:
            raise RepositoryRegistryError("registry needs a non-empty grants list")
        grants: list[RepositoryGrant] = []
        for index, raw in enumerate(raw_grants):
            if not isinstance(raw, dict):
                raise RepositoryRegistryError(f"grant {index} must be an object")
            pattern = raw.get("pattern")
            access = raw.get("access")
            reason = raw.get("reason", "")
            if not isinstance(pattern, str):
                raise RepositoryRegistryError(f"grant {index} needs a pattern string")
            owner, separator, name = pattern.partition("/")
            if (
                not separator
                or _OWNER_PART.fullmatch(owner) is None
                or (name != "*" and _REPOSITORY_PART.fullmatch(name) is None)
                or name in {".", ".."}
            ):
                raise RepositoryRegistryError(f"grant {index} has an invalid pattern: {pattern!r}")
            if access not in GRANTABLE:
                raise RepositoryRegistryError(
                    f"grant {index} has an unknown access {access!r}; expected one of "
                    + ", ".join(sorted(GRANTABLE))
                )
            if not isinstance(reason, str):
                raise RepositoryRegistryError(f"grant {index} needs a reason string")
            grants.append(RepositoryGrant(pattern=pattern, access=access, reason=reason))
        return cls(version=version, grants=tuple(grants), path=path)

    @classmethod
    def from_file(cls, path: str | Path) -> "RepositoryRegistry":
        location = Path(path)
        try:
            raw = location.read_text(encoding="utf-8")
        except OSError as exc:
            raise RepositoryRegistryError(f"registry is unreadable: {exc}") from exc
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RepositoryRegistryError(f"registry is not valid JSON: {exc}") from exc
        return cls.from_payload(payload, path=str(location))

    def grant_for(self, repository: str) -> RepositoryGrant | None:
        """Return the first grant that matches, or None when nothing matches."""
        parts = split_repository(repository)
        if parts is None:
            return None
        owner, _name = parts
        key = repository.casefold()
        for grant in self.grants:
            if grant.is_wildcard:
                if grant.owner == owner.casefold():
                    return grant
            elif grant.pattern.casefold() == key:
                return grant
        return None

    def access_for(self, repository: str) -> str:
        grant = self.grant_for(repository)
        return ACCESS_DENIED if grant is None else grant.access

    def allows(self, repository: str) -> bool:
        return self.access_for(repository) != ACCESS_DENIED

    def is_review_only(self, repository: str) -> bool:
        return self.access_for(repository) == ACCESS_REVIEW_ONLY

    def snapshot(self, repository: str) -> dict[str, str]:
        """The decision to record when a task is claimed.

        A later edit to the registry cannot widen a running task, because the
        claim keeps this copy instead of re-reading the file.
        """
        grant = self.grant_for(repository)
        return {
            "repository": repository if isinstance(repository, str) else "",
            "access": ACCESS_DENIED if grant is None else grant.access,
            "pattern": "" if grant is None else grant.pattern,
            "registry_version": self.version,
        }

    def audit_rows(self, repositories: Iterator[str] | None = None) -> list[dict[str, str]]:
        """One row per pattern, plus one per supplied repository under it."""
        rows: list[dict[str, str]] = []
        for grant in self.grants:
            rows.append({
                "pattern": grant.pattern,
                "access": grant.access,
                "reason": grant.reason,
                "source": self.path,
            })
        for repository in repositories or ():
            grant = self.grant_for(repository)
            rows.append({
                "pattern": repository,
                "access": ACCESS_DENIED if grant is None else grant.access,
                "reason": "" if grant is None else grant.reason,
                "source": "" if grant is None else f"{self.path}#{grant.pattern}",
            })
        return rows


@lru_cache(maxsize=1)
def _load(path: str) -> RepositoryRegistry:
    return RepositoryRegistry.from_file(path)


def load_registry(path: str | Path | None = None) -> RepositoryRegistry:
    """Load a registry; the default file is read once per process."""
    location = DEFAULT_REGISTRY_PATH if path is None else Path(path)
    return _load(str(location))


def clear_cache() -> None:
    _load.cache_clear()


def access_for(repository: str, *, path: str | Path | None = None) -> str:
    try:
        registry = load_registry(path)
    except RepositoryRegistryError:
        # Fail closed: an unreadable registry grants nothing.
        return ACCESS_DENIED
    return registry.access_for(repository)


def snapshot_for(repository: str, *, path: str | Path | None = None) -> dict[str, str]:
    try:
        registry = load_registry(path)
    except RepositoryRegistryError:
        return {
            "repository": repository if isinstance(repository, str) else "",
            "access": ACCESS_DENIED,
            "pattern": "",
            "registry_version": "",
        }
    return registry.snapshot(repository)
