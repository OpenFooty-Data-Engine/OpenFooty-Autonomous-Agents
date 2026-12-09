"""Parse GitHub issue-form submissions into validated queued tasks."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from openfooty_agents.coordinator.intake import enqueue_task, parse_task_definition
from openfooty_agents.integrations.github_ledger import (
    DEFAULT_REPOSITORY,
    GitHubContentsLedgerStore,
    LedgerStoreError,
)


def _sections(body: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current = None
    for line in body.splitlines():
        if line.startswith("### "):
            current = line[4:].strip()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    return {key: "\n".join(value).strip() for key, value in sections.items()}


def _lines(value: str) -> list[str]:
    output = []
    for line in value.splitlines():
        item = line.strip()
        if item.startswith(("- ", "* ")):
            item = item[2:].strip()
        if item:
            output.append(item)
    return output


def _json_array(value: str) -> list[dict]:
    text = value.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        raise ValueError("Work items must be a valid JSON array") from None
    if not isinstance(parsed, list) or not parsed or any(not isinstance(item, dict) for item in parsed):
        raise ValueError("Work items must be a non-empty JSON array of objects")
    return parsed


def _trusted_authors_from_policy(raw_policy: str) -> set[str]:
    """Return only non-empty author logins from an owner-controlled policy."""
    try:
        policy = json.loads(raw_policy) if raw_policy else {}
    except json.JSONDecodeError:
        return set()
    configured = policy.get("trusted_submitter_logins", []) if isinstance(policy, dict) else []
    if not isinstance(configured, list):
        return set()
    return {login.strip() for login in configured if isinstance(login, str) and login.strip()}


def parse_issue_task(event: dict, *, trusted_authors: set[str] | None = None):
    if not isinstance(event, dict) or event.get("action") != "opened":
        raise ValueError("Only newly opened task issues are accepted")
    repository = event.get("repository")
    if not isinstance(repository, dict) or repository.get("full_name") != DEFAULT_REPOSITORY:
        raise ValueError("Task issue must originate in the central agent repository")
    issue = event.get("issue")
    if not isinstance(issue, dict):
        raise ValueError("GitHub issue payload is missing")
    association = issue.get("author_association")
    author = issue.get("user")
    author_login = author.get("login") if isinstance(author, dict) else None
    trusted = trusted_authors or set()
    if association not in {"OWNER", "MEMBER", "COLLABORATOR"} and author_login not in trusted:
        if not trusted:
            raise ValueError("No trusted task submitter allowlist is configured")
        raise ValueError("Task submitter is not in the configured trusted owner allowlist")
    number = issue.get("number")
    title = issue.get("title")
    body = issue.get("body")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError("GitHub issue number is invalid")
    if not isinstance(title, str) or not title.startswith("[Agent Task] "):
        raise ValueError("Issue is not an agent-task submission")
    if not isinstance(body, str) or len(body.encode("utf-8")) > 65_536:
        raise ValueError("Issue body is missing or exceeds the 64 KiB limit")

    fields = _sections(body)
    required = {
        "Target repository",
        "Agent seat",
        "Priority",
        "Work items (JSON array)",
        "Task acceptance criteria",
    }
    if not required.issubset(fields):
        raise ValueError("Issue form is missing required task sections")
    try:
        priority = int(fields["Priority"])
        max_attempts = int(fields.get("Maximum attempts", "3") or "3")
    except ValueError:
        raise ValueError("Priority and maximum attempts must be numeric") from None
    if priority not in (1, 2, 3, 4) or max_attempts not in (1, 2, 3):
        raise ValueError("Priority or retry limit is outside the issue-form options")

    payload = {
        "task_id": f"issue-{number}",
        "repository": fields["Target repository"].strip(),
        "role": fields["Agent seat"].strip(),
        "title": title[len("[Agent Task] "):].strip(),
        "priority": priority,
        "work_items": _json_array(fields["Work items (JSON array)"]),
        "acceptance_criteria": _lines(fields["Task acceptance criteria"]),
        "dependencies": _lines(fields.get("Dependencies (optional)", "")),
        "max_attempts": max_attempts,
    }
    return parse_task_definition(json.dumps(payload))



def _refresh_authoritative_issue_authorization(event: dict, token: str) -> dict:
    """Refresh stale issue-event author metadata from GitHub before trusting it."""
    repository = event.get("repository") if isinstance(event, dict) else None
    issue = event.get("issue") if isinstance(event, dict) else None
    if not isinstance(repository, dict) or not isinstance(issue, dict):
        raise ValueError("GitHub issue payload is missing")
    repo_name = repository.get("full_name")
    number = issue.get("number")
    if (
        not isinstance(repo_name, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo_name)
        or isinstance(number, bool)
        or not isinstance(number, int)
        or number < 1
    ):
        raise ValueError("GitHub issue identity is invalid")
    url = f"https://api.github.com/repos/{repo_name}/issues/{number}"
    request = Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "OpenFooty-Agent-Task-Intake",
    })
    try:
        with urlopen(request, timeout=10) as response:
            metadata = json.loads(response.read(65_537).decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("Could not verify task submitter against GitHub") from None
    if not isinstance(metadata, dict) or metadata.get("number") != number:
        raise ValueError("GitHub returned mismatched issue metadata")
    event_author = issue.get("user")
    current_author = metadata.get("user")
    event_login = event_author.get("login") if isinstance(event_author, dict) else None
    current_login = current_author.get("login") if isinstance(current_author, dict) else None
    if not event_login or current_login != event_login:
        raise ValueError("GitHub issue author changed or could not be verified")
    refreshed = dict(event)
    refreshed_issue = dict(issue)
    refreshed_issue["author_association"] = metadata.get("author_association")
    refreshed_issue["user"] = current_author
    refreshed["issue"] = refreshed_issue
    return refreshed

def main() -> int:
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    try:
        if not event_path:
            raise ValueError("GitHub event path is missing")
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        if not token:
            raise ValueError("GitHub token is required to verify task submitter")
        event = _refresh_authoritative_issue_authorization(event, token)
        raw_policy = os.environ.get("OPENFOOTY_RUNTIME_POLICY_JSON", "").strip()
        if not raw_policy:
            policy_path = Path(__file__).resolve().parents[2] / "config" / "runtime_policy.json"
            try:
                raw_policy = policy_path.read_text(encoding="utf-8")
            except OSError:
                raw_policy = ""
        trusted_authors = _trusted_authors_from_policy(raw_policy)
        task = parse_issue_task(event, trusted_authors=trusted_authors)
        store = GitHubContentsLedgerStore()
        result = enqueue_task(store, task)
    except ValueError as exc:
        # Validation messages are fixed, non-secret diagnostics; never log the
        # issue body, task payload, credentials, or provider responses.
        print(json.dumps({
            "ok": False,
            "error": "invalid_task_or_configuration",
            "detail": str(exc)[:180],
        }, sort_keys=True))
        return 2
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        print(json.dumps({"ok": False, "error": "invalid_task_or_configuration"}))
        return 2
    except LedgerStoreError:
        print(json.dumps({"ok": False, "error": "ledger_unavailable"}))
        return 3

    output = {
        "ok": True,
        "created": result.created,
        "task_ids": list(result.task_ids),
        "split_count": result.split_count,
    }
    print(json.dumps(output, sort_keys=True))
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as stream:
            stream.write(f"created={'true' if result.created else 'false'}\n")
            stream.write(f"task_ids={','.join(result.task_ids)}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
