"""Task-aware Gemini model selection with persistent per-model quota cooldowns.

Only models explicitly listed in GEMINI_FREE_MODELS are eligible. This is an
owner-maintained allowlist based on the active AI Studio project; model
availability or a public free-tier label alone is not proof of entitlement.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo
import json
import logging
import os
import tempfile

from openfooty_agents.providers.http_adapters import (
    ModelResponse, ProviderConfig, ProviderError, generate, load_provider_config,
)
from openfooty_agents.providers.routing import FailureKind

PACIFIC = ZoneInfo("America/Los_Angeles")
_LOGGER = logging.getLogger(__name__)

# Ordered preference by task. Live/audio models are deliberately separated
# from normal text generation; do not send Live model IDs to generateContent.
# Only generateContent-capable models belong in these task profiles.
# Gemma 4 is hosted by the Gemini API and has Free-tier pricing; the owner's
# GEMINI_FREE_MODELS variable remains the final project-specific allowlist.
TASK_MODEL_ORDER: dict[str, tuple[str, ...]] = {
    "engineering": (
        "gemini-3.8-flash", "gemini-3.6-flash",
        "gemma-4-31b-it", "gemma-4-26b-a4b-it",
        "gemini-3.1-flash-lite", "gemini-2.5-flash-lite",
    ),
    # Code patches require Gemini's constrained structured-output capability.
    # Keep this route to supported Gemini text models; Gemma and specialized
    # Gemini models are not patch-generation fallbacks.
    "code_patch": (
        "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
        "gemini-3.8-flash", "gemini-2.5-flash-lite",
    ),
    "complex_reasoning": (
        "gemini-3.8-flash", "gemini-3.6-flash",
        "gemma-4-31b-it", "gemma-4-26b-a4b-it",
        "gemini-3.1-flash-lite", "gemini-2.5-flash-lite",
    ),
    # Evidence reviews request Gemini's constrained JSON response schema.
    # Gemma 4 is excluded here because its HTTP 400 schema/configuration
    # failure must not block the remaining allowlisted Gemini text models.
    "evidence_review": (
        "gemini-3.8-flash", "gemini-3.6-flash",
        "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
        "gemini-2.5-flash-lite",
    ),
    "research": (
        "gemini-3.8-flash", "gemini-3.6-flash",
        "gemma-4-31b-it", "gemma-4-26b-a4b-it",
        "gemini-3.1-flash-lite", "gemini-2.5-flash-lite",
    ),
    "classification": (
        "gemini-3.1-flash-lite", "gemini-2.5-flash-lite",
        "gemma-4-26b-a4b-it", "gemma-4-31b-it",
        "gemini-3.6-flash", "gemini-3.8-flash",
    ),
    # Scheduled data-completion investigation is evidence-first. Gemini is
    # called through ordinary generateContent without Google Search grounding.
    # The low-latency flash-lite models are tried before larger models so a
    # bounded completion run does not stall on one slow model.
    "completion_investigation": (
        "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
        "gemini-3.8-flash", "gemini-3.6-flash",
    ),
    "live_audio": ("gemini-4-live", "gemini-3.8-live-extended-thinking", "gemini-3.8-live"),
}
LIVE_MODELS = frozenset(TASK_MODEL_ORDER["live_audio"])

# These IDs have different APIs or purposes and must not enter text generation.
SPECIALIZED_MODELS = frozenset({
    "gemini-embedding-001", "gemini-embedding-2",
    "gemini-decision-1",
    "antigravity-preview-09-2026", "lyria-realtime-exp",
    "gemini-4-hydrogen",
})


@dataclass(frozen=True)
class ModelChoice:
    model: str
    task: str
    rank: int


class QuotaLedger:
    """Atomic JSON cooldown ledger; place on shared persistent storage in production."""
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}

    def unavailable_until(self, model: str, now: datetime | None = None) -> datetime | None:
        raw = self._read().get(model)
        if not isinstance(raw, str):
            return None
        try:
            until = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if until.tzinfo is None:
            return None
        return None if (now or datetime.now(timezone.utc)) >= until else until

    def _store_expiry(self, model: str, expiry: datetime) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = self._read()
        data[model] = expiry.astimezone(timezone.utc).isoformat()
        fd, temp_name = tempfile.mkstemp(prefix=self.path.name, dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def mark_temporarily_unavailable(
        self, model: str, retry_after_seconds: float = 60,
        now: datetime | None = None,
    ) -> datetime:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        seconds = min(3600.0, max(1.0, float(retry_after_seconds)))
        expiry = current + timedelta(seconds=seconds)
        self._store_expiry(model, expiry)
        return expiry

    def mark_daily_exhausted(self, model: str, now: datetime | None = None) -> datetime:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        local = current.astimezone(PACIFIC)
        reset = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        self._store_expiry(model, reset)
        return reset



class GitHubQuotaLedger(QuotaLedger):
    """Shared durable quota ledger stored in the private central GitHub repository.

    GitHub Contents writes use blob-SHA compare-and-swap. Conflicts are reloaded
    and merged; no stale worker can silently overwrite another model's cooldown.
    """
    def __init__(
        self,
        token: str | None = None,
        repository: str = "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents",
        branch: str = "agent-ledger",
        path: str = "state/gemini-quota-ledger.json",
    ):
        self.token = (token or os.environ.get("GITHUB_TOKEN", "")).strip()
        if not self.token:
            raise ProviderError("gemini", FailureKind.CONFIGURATION)
        if repository != "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents":
            raise ValueError("Quota ledger writes are restricted to the central private repository")
        if not branch or "/" in branch or path.startswith("/") or ".." in path.split("/"):
            raise ValueError("Invalid quota ledger location")
        self.repository, self.branch, self.path = repository, branch, path

    def _url(self) -> str:
        from urllib.parse import quote
        owner, name = self.repository.split("/", 1)
        return (
            "https://api.github.com/repos/" + quote(owner) + "/" + quote(name)
            + "/contents/" + quote(self.path, safe="/")
        )

    def _request(self, method: str, payload: dict | None = None) -> dict:
        from urllib.request import Request, urlopen
        from urllib.error import HTTPError, URLError
        from urllib.parse import urlencode
        import base64
        url = self._url()
        if method == "GET":
            url += "?" + urlencode({"ref": self.branch})
        headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "OpenFooty-Gemini-Quota-Ledger",
        }
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        try:
            with urlopen(Request(url, data=data, method=method, headers=headers), timeout=20) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            if method == "GET" and exc.code == 404:
                return {}
            if exc.code in (409, 422):
                raise RuntimeError("quota ledger compare-and-swap conflict") from None
            raise RuntimeError("quota ledger request rejected") from None
        except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
            raise RuntimeError("quota ledger transport failure") from None

    def _read(self) -> dict:
        import base64
        payload = self._request("GET")
        content = payload.get("content")
        if not isinstance(content, str):
            return {}
        try:
            data = json.loads(base64.b64decode(content).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise RuntimeError("quota ledger contents are invalid") from None
        return data if isinstance(data, dict) else {}

    def _write(self, desired: dict) -> None:
        import base64
        for _ in range(5):
            current_payload = self._request("GET")
            current = {}
            sha = current_payload.get("sha")
            raw = current_payload.get("content")
            if isinstance(raw, str):
                try:
                    parsed = json.loads(base64.b64decode(raw).decode("utf-8"))
                    current = parsed if isinstance(parsed, dict) else {}
                except (ValueError, UnicodeDecodeError):
                    raise RuntimeError("quota ledger contents are invalid") from None
            merged = dict(current)
            for model, expiry in desired.items():
                prior = merged.get(model)
                if not isinstance(prior, str) or (isinstance(expiry, str) and expiry > prior):
                    merged[model] = expiry
            body = {
                "message": "Update shared Gemini model quota cooldowns",
                "content": base64.b64encode(json.dumps(merged, sort_keys=True).encode("utf-8")).decode("ascii"),
                "branch": self.branch,
            }
            if isinstance(sha, str) and sha:
                body["sha"] = sha
            try:
                self._request("PUT", body)
                return
            except RuntimeError as exc:
                if "conflict" not in str(exc):
                    raise
        raise RuntimeError("quota ledger remained contended after five compare-and-swap attempts")

    def mark_temporarily_unavailable(
        self, model: str, retry_after_seconds: float = 60,
        now: datetime | None = None,
    ) -> datetime:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        seconds = min(3600.0, max(1.0, float(retry_after_seconds)))
        expiry = current + timedelta(seconds=seconds)
        self._write({model: expiry.astimezone(timezone.utc).isoformat()})
        return expiry

    def mark_daily_exhausted(self, model: str, now: datetime | None = None) -> datetime:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        local = current.astimezone(PACIFIC)
        reset = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        self._write({model: reset.astimezone(timezone.utc).isoformat()})
        return reset


def configured_free_models(environ: dict[str, str] | None = None) -> tuple[str, ...]:
    """Return only exact model IDs explicitly verified as free for this project."""
    values = os.environ if environ is None else environ
    raw = values.get("GEMINI_FREE_MODELS", "")
    allowed = {item.strip() for item in raw.split(",") if item.strip()}
    known = {model for order in TASK_MODEL_ORDER.values() for model in order}
    return tuple(sorted(allowed & known))


def choose_gemini_model(
    task: str,
    free_models: Iterable[str],
    ledger: QuotaLedger | None = None,
    now: datetime | None = None,
    preferred_model: str | None = None,
) -> ModelChoice:
    """Choose the requested eligible model first, then task-ranked free fallbacks."""
    order = TASK_MODEL_ORDER.get(task)
    if order is None:
        raise ValueError("Unknown Gemini task")
    allowed = set(free_models)
    ordered = list(order)
    if preferred_model and preferred_model in order:
        ordered.remove(preferred_model)
        ordered.insert(0, preferred_model)
    cooling_until = []
    current = now or datetime.now(timezone.utc)
    for rank, model in enumerate(ordered):
        if model not in allowed:
            continue
        unavailable = ledger.unavailable_until(model, now) if ledger is not None else None
        if unavailable is not None:
            cooling_until.append(unavailable)
            continue
        return ModelChoice(model=model, task=task, rank=rank)
    if cooling_until:
        next_available = min(cooling_until)
        retry_after = max(0.0, (next_available - current).total_seconds())
        raise ProviderError("gemini", FailureKind.COOLDOWN, retry_after_seconds=retry_after)
    if not allowed:
        raise ProviderError("gemini", FailureKind.CONFIGURATION)
    raise ProviderError("gemini", FailureKind.QUOTA_EXHAUSTED)


def generate_gemini_with_model_fallback(
    task: str,
    prompt: str,
    *,
    ledger: QuotaLedger,
    free_models: Iterable[str] | None = None,
    timeout_seconds: int = 45,
    max_tokens: int = 2048,
    response_mime_type: str | None = None,
    response_schema: dict | None = None,
    preferred_model: str | None = None,
    grounding: bool = False,
) -> ModelResponse:
    """Generate with free models, using short cooldowns unless RPD is explicit.

    A provider response that identifies a daily quota uses the Pacific reset.
    Other 429s use Retry-After when supplied, otherwise a short 60-second
    cooldown, capped at one hour. This avoids treating RPM/TPM as daily limits.
    """
    if task == "live_audio":
        raise ValueError("Live audio models require the dedicated Gemini Live API adapter")
    candidates = tuple(free_models if free_models is not None else configured_free_models())
    # generateContent is a text route. A Live model can never be dispatched here,
    # even if an owner allowlist accidentally contains one.
    candidates = tuple(model for model in candidates if model not in LIVE_MODELS)
    # Honour the model explicitly selected for this run when it is supported
    # and allowlisted; only then use task-ranked free fallbacks.
    preferred_model = (preferred_model or os.environ.get("GEMINI_MODEL", "")).strip()
    if not candidates:
        raise ProviderError("gemini", FailureKind.CONFIGURATION)
    config_env = dict(os.environ)
    config_env["GEMINI_MODEL"] = preferred_model if preferred_model in candidates else candidates[0]
    base = load_provider_config("gemini", config_env)
    attempted: set[str] = set()
    transient_cooldowns: list[datetime] = []
    daily_quota_failures = 0
    model_not_found_failures = 0
    while True:
        remaining = tuple(model for model in candidates if model not in attempted)
        if not remaining:
            if daily_quota_failures:
                raise ProviderError("gemini", FailureKind.QUOTA_EXHAUSTED, daily_quota_exhausted=True)
            if transient_cooldowns:
                next_available = min(transient_cooldowns)
                retry_after = max(0.0, (next_available - datetime.now(timezone.utc)).total_seconds())
                raise ProviderError(
                    "gemini", FailureKind.COOLDOWN,
                    retry_after_seconds=retry_after, transient_cooldown=True,
                )
            if model_not_found_failures:
                raise ProviderError("gemini", FailureKind.CONFIGURATION, 404)
            raise ProviderError("gemini", FailureKind.QUOTA_EXHAUSTED)
        choice = choose_gemini_model(
            task, remaining, ledger, preferred_model=preferred_model,
        )
        attempted.add(choice.model)
        config = replace(base, model=choice.model)
        try:
            return generate(
                "gemini", prompt, config=config,
                timeout_seconds=timeout_seconds, max_tokens=max_tokens,
                response_mime_type=response_mime_type,
                response_schema=response_schema,
                grounding=grounding,
            )
        except ProviderError as exc:
            # Keep provider failures observable without recording prompts,
            # response bodies, request URLs, headers, or credentials. This is
            # especially important when the outer coordinator falls back to a
            # second provider and would otherwise hide the Gemini failure.
            failure_event = {
                "event": "gemini_model_request_failed",
                "provider": "gemini",
                "model": choice.model,
                "task_profile": task,
                "failure_kind": exc.kind.value,
                "status_code": exc.status_code,
                "json_mode": response_mime_type == "application/json",
                "schema_requested": response_schema is not None,
                "daily_quota_exhausted": bool(exc.daily_quota_exhausted),
                "retry_after_present": exc.retry_after_seconds is not None,
            }
            _LOGGER.info(
                "OPENFOOTY_GEMINI_MODEL_DIAGNOSTIC %s",
                json.dumps(failure_event, sort_keys=True),
            )
            # A 404 from the native Gemini generateContent model route means
            # this exact model is unavailable or does not support that method.
            # Skip only this candidate; never add models or change the free allowlist.
            # If all candidates return 404, report configuration failure (not quota).
            if exc.kind is FailureKind.CONFIGURATION and exc.status_code == 404:
                model_not_found_failures += 1
                continue
            if exc.kind in (FailureKind.QUOTA_EXHAUSTED, FailureKind.TRANSIENT):
                if exc.kind is FailureKind.QUOTA_EXHAUSTED and exc.daily_quota_exhausted:
                    ledger.mark_daily_exhausted(choice.model)
                    daily_quota_failures += 1
                else:
                    # A transient 5xx/timeout should not immediately push a
                    # structured code-patch task to a provider that cannot
                    # enforce Gemini's response schema. Cool down this model
                    # briefly and try the next allowlisted Gemini text model.
                    # The failed and successful model IDs remain visible in
                    # the secret-safe diagnostics.
                    expiry = ledger.mark_temporarily_unavailable(
                        choice.model, exc.retry_after_seconds or 60,
                    )
                    transient_cooldowns.append(expiry)
                continue
            raise
