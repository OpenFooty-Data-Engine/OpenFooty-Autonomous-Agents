"""Operator-only, on-demand Gemini Live investigation for one queue item.

This entry point is deliberately not registered in the roster's scheduled route
and is not dispatchable by the coordinator. It exists so an operator can compare
one grounded Live response with the scheduled generateContent route.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

from openfooty_agents.execution.completion_worker import (
    build_investigation_prompt,
    parse_json_object,
    validate_candidate,
)
from openfooty_agents.providers.gemini_model_router import QuotaLedger
from openfooty_agents.providers.live_api import generate_live_text


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _validate_json(text: str) -> None:
    parse_json_object(text)


def investigate_item(
    item: Mapping[str, Any],
    *,
    model: str | None = None,
    environ: Mapping[str, str] | None = None,
    ledger=None,
) -> dict[str, Any]:
    """Run one grounded Live turn and return a locally validated candidate."""
    prompt = build_investigation_prompt(item)
    response = asyncio.run(generate_live_text(
        prompt,
        model=model,
        environ=environ,
        ledger=ledger or QuotaLedger("completion-run/live_quota_ledger.json"),
        grounding=True,
        validate=_validate_json,
    ))
    envelope = parse_json_object(response.text)
    return validate_candidate(
        item,
        envelope,
        model_id=response.model,
        prompt_sha256=_sha256(prompt),
        response_sha256=_sha256(response.text),
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="openfooty-completion-live",
        description=(
            "On-demand, operator-triggered Gemini Live investigation for one "
            "completion-queue item. This route is never scheduled."
        ),
    )
    parser.add_argument("item_json", help="Path to one queue item JSON object")
    parser.add_argument("--model", help="An approved Live model ID")
    parser.add_argument("--output", help="Optional path for the validated candidate JSON")
    args = parser.parse_args(argv)

    payload = json.loads(Path(args.item_json).read_text(encoding="utf-8"))
    if isinstance(payload, dict) and "items" in payload:
        raise SystemExit("Pass one queue item, not a whole queue")
    if not isinstance(payload, dict):
        raise SystemExit("The item file must contain one JSON object")

    candidate = investigate_item(payload, model=args.model)
    text = json.dumps(candidate, indent=2, sort_keys=True)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
