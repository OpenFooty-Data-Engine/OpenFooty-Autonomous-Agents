"""Shared GitHub evidence selection used by both settlement gates.

The completion gate and the merge gate read the same pull request with
different credentials and different evidence packets. Selection rules that
decide *which* run or review is authoritative must still be identical, or one
gate can approve what the other blocks.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

_EPOCH = datetime.min.replace(tzinfo=timezone.utc)
MALFORMED_REVIEW_REASON = "Review evidence is malformed"


class ReviewSelection(dict[str, Any]):
    """Latest review per login, plus whether any review was unattributable."""

    def __init__(self, *args: Any, malformed: bool = False, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.malformed = malformed


def _instant(value: Any) -> datetime:
    """Parse an ISO-8601 timestamp into an aware UTC instant.

    GitHub normally sends UTC ``Z`` timestamps, but a mixed-offset value would
    sort incorrectly as a string. Unparseable values sort first so they cannot
    masquerade as the newest evidence.
    """
    if not isinstance(value, str) or not value:
        return _EPOCH
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return _EPOCH
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _value(item: Any, key: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(key)
    return getattr(item, key, None)


def latest_check_runs(items: Iterable[Any]) -> dict[str, Any]:
    """Return the newest run per check name.

    GitHub branch protection evaluates the latest run for a required check, so
    an earlier failure is cleared by a successful rerun. Both gates must use
    the same winner.
    """
    latest: dict[str, Any] = {}
    ordered = sorted(
        (item for item in items if item is not None),
        key=lambda item: _instant(
            _value(item, "completed_at")
            or _value(item, "started_at")
            or _value(item, "created_at")
        ),
        reverse=True,
    )
    for item in ordered:
        latest.setdefault(str(_value(item, "name") or ""), item)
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
    return str(_value(review, "submitted_at") or "")


def _review_state(review: Any) -> str:
    return str(_value(review, "state") or "")


def latest_review_by_login(reviews: Iterable[Any]) -> ReviewSelection:
    """Return each reviewer's latest submitted review.

    A reviewer's newest decision supersedes their earlier one. A later approval
    clears an earlier change request, and a later change request overrides an
    earlier approval.

    Pending reviews have no decision and are ignored. Any other review without
    a reviewer or submission time cannot be attributed; it is excluded and the
    result is marked malformed so both gates fail closed explicitly.
    """
    latest: dict[str, Any] = {}
    malformed = False
    for review in reviews:
        if _review_state(review) == "PENDING":
            continue
        login = _review_login(review)
        submitted = _review_submitted_at(review)
        if not login or not submitted:
            malformed = True
            continue
        previous = latest.get(login)
        current_at = _instant(submitted)
        previous_at = _instant(_review_submitted_at(previous)) if previous else None
        if (
            previous is None
            or current_at > previous_at
            or (
                current_at == previous_at
                and _review_state(review) == "CHANGES_REQUESTED"
            )
        ):
            latest[login] = review
    return ReviewSelection(latest, malformed=malformed)
