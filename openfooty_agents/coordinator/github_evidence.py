"""Shared GitHub evidence selection used by both settlement gates.

The completion gate and the merge gate read the same pull request with
different credentials and different evidence packets. Selection rules that
decide *which* run or review is authoritative must still be identical, or one
gate can approve what the other blocks.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def _timestamp(item: Any) -> str:
    if isinstance(item, Mapping):
        return str(
            item.get("completed_at")
            or item.get("started_at")
            or item.get("created_at")
            or ""
        )
    return str(
        getattr(item, "completed_at", "")
        or getattr(item, "started_at", "")
        or getattr(item, "created_at", "")
        or ""
    )


def latest_check_runs(items: Iterable[Any]) -> dict[str, Any]:
    """Return the newest run per check name.

    GitHub branch protection evaluates the latest run for a required check, so
    an earlier failure is cleared by a successful rerun. Both gates must use
    the same winner.
    """
    latest: dict[str, Any] = {}
    ordered = sorted(
        (item for item in items if item is not None),
        key=_timestamp,
        reverse=True,
    )
    for item in ordered:
        if isinstance(item, Mapping):
            name = str(item.get("name", ""))
        else:
            name = str(getattr(item, "name", ""))
        latest.setdefault(name, item)
    return latest


def _review_login(review: Any) -> str:
    if isinstance(review, Mapping):
        login = review.get("login")
        if isinstance(login, str) and login:
            return login
        user = review.get("user")
        return str((user or {}).get("login", "")) if isinstance(user, Mapping) else ""
    return str(getattr(review, "login", "") or "")


def _review_submitted_at(review: Any) -> str:
    if isinstance(review, Mapping):
        return str(review.get("submitted_at") or "")
    return str(getattr(review, "submitted_at", "") or "")


def latest_review_by_login(reviews: Iterable[Any]) -> dict[str, Any]:
    """Return each reviewer's latest submitted review.

    A reviewer's newest decision supersedes their earlier one. A later approval
    clears an earlier change request, and a later change request overrides an
    earlier approval.
    """
    latest: dict[str, Any] = {}
    for review in reviews:
        login = _review_login(review)
        submitted = _review_submitted_at(review)
        if not login or not submitted:
            continue
        previous = latest.get(login)
        if previous is None or submitted >= _review_submitted_at(previous):
            latest[login] = review
    return latest
