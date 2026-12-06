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
import os
import tempfile

from openfooty_agents.providers.http_adapters import (
    ModelResponse, ProviderConfig, ProviderError, generate, load_provider_config,
)
from openfooty_agents.providers.routing import FailureKind

PACIFIC = ZoneInfo("America/Los_Angeles")

# Ordered preference by task. Live/audio models are deliberately separated
# from normal text generation; do not send Live model IDs to generateContent.
TASK_MODEL_ORDER: dict[str, tuple[str, ...]] = {
    "engineering": ("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash-lite"),
    "complex_reasoning": ("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.1-pro-preview", "gemini-3.5-flash-lite"),
    "evidence_review": ("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash-lite"),
    "research": ("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash-lite"),
    "classification": ("gemini-3.5-flash-lite", "gemini-2.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash"),
    "live_audio": ("gemini-3.8-live-extended-thinking", "gemini-3.8-live", "gemini-3.1-flash-live-preview"),
}
LIVE_MODELS = frozenset(TASK_MODEL_ORDER["live_audio"])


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

    def mark_daily_exhausted(self, model: str, now: datetime | None = None) -> datetime:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        local = current.astimezone(PACIFIC)
        reset = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = self._read()
        data[model] = reset.astimezone(timezone.utc).isoformat()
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
) -> ModelChoice:
    """Choose the highest-ranked eligible model for a task; fail closed."""
    order = TASK_MODEL_ORDER.get(task)
    if order is None:
        raise ValueError("Unknown Gemini task")
    allowed = set(free_models)
    for rank, model in enumerate(order):
        if model not in allowed:
            continue
        if ledger is not None and ledger.unavailable_until(model, now):
            continue
        return ModelChoice(model=model, task=task, rank=rank)
    raise ProviderError("gemini", FailureKind.QUOTA_EXHAUSTED)


def generate_gemini_with_model_fallback(
    task: str,
    prompt: str,
    *,
    ledger: QuotaLedger,
    free_models: Iterable[str] | None = None,
    timeout_seconds: int = 45,
    max_tokens: int = 2048,
) -> ModelResponse:
    """Generate using task-best free model; skip models after 429 until Pacific reset.

    A 429 is conservatively treated as model exhaustion because Gemini's public
    error surface may not reliably distinguish RPM, TPM and RPD in every SDK/
    gateway response. This prevents repeated quota-consuming probes.
    """
    if task == "live_audio":
        raise ValueError("Live audio models require the dedicated Gemini Live API adapter")
    base = load_provider_config("gemini")
    candidates = tuple(free_models if free_models is not None else configured_free_models())
    attempted: set[str] = set()
    while True:
        remaining = tuple(model for model in candidates if model not in attempted)
        choice = choose_gemini_model(task, remaining, ledger)
        attempted.add(choice.model)
        config = replace(base, model=choice.model)
        try:
            return generate(
                "gemini", prompt, config=config,
                timeout_seconds=timeout_seconds, max_tokens=max_tokens,
            )
        except ProviderError as exc:
            if exc.kind is FailureKind.QUOTA_EXHAUSTED:
                ledger.mark_daily_exhausted(choice.model)
                continue
            raise
