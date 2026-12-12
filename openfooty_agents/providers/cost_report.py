"""Zero-cost provider usage report for one coordinator run."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from openfooty_agents.providers.cooldowns import CooldownLedger
from openfooty_agents.providers.http_adapters import provider_usage_snapshot
from openfooty_agents.providers.readiness import inspect_provider_readiness


def build_cost_report(
    environ: Mapping[str, str] | None = None,
    *,
    run_summary: dict | None = None,
    ledger: CooldownLedger | None = None,
) -> dict:
    values = os.environ if environ is None else environ
    readiness = inspect_provider_readiness(values)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "zero_cost_policy": True,
        "paid_spend_usd": 0,
        "worker_id": values.get("OPENFOOTY_WORKER_ID", ""),
        "run_id": values.get("GITHUB_RUN_ID", ""),
        "ready_providers": readiness["ready_providers"],
        "providers": readiness["providers"],
        "provider_calls": provider_usage_snapshot(),
        "cooldowns": (ledger or CooldownLedger()).snapshot(),
        "run": run_summary or {},
        "network_requests_made": False,
        "credentials_printed": False,
    }


def write_cost_report(path: str | Path, **kwargs) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(build_cost_report(**kwargs), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return target
