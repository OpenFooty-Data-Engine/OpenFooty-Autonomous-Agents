"""Single bounded corrective-format retry for invalid model patch envelopes."""
from __future__ import annotations

import copy
from typing import Callable, Type


def recover_structured_output(
    invoke: Callable[[dict], dict],
    payload: dict,
    accept: Callable[[dict], dict],
    invalid_response: Type[Exception],
    provider_name: str,
) -> dict:
    """Retry once only for repairable formatting/schema errors, never refusals."""
    try:
        return accept(invoke(payload))
    except invalid_response as exc:
        message = str(exc)
        lowered = message.casefold()
        if any(term in lowered for term in (
            "declined the requested patch", "blocked the response", "safety", "refusal"
        )):
            raise
        retry_payload = copy.deepcopy(payload)
        messages = retry_payload.get("messages")
        if not isinstance(messages, list) or not messages:
            raise
        repair = (
            "CORRECTIVE FORMAT RETRY (one attempt only): Your previous response failed "
            "validation with this error: " + message[:1200] + ". Return exactly one "
            "complete JSON object matching the original required schema: keys summary "
            "and changes; changes must contain exactly one complete entry for every "
            "permitted path. Do not explain outside JSON. Do not omit, duplicate, or "
            "partially emit files. Preserve all original safety and path restrictions."
        )
        target = next((item for item in reversed(messages) if item.get("role") == "user"), None)
        if target is None or not isinstance(target.get("content"), str):
            raise
        target["content"] += "\n\n" + repair
        if retry_payload == payload:
            raise
        # Exactly one corrective retry. A second validation failure propagates.
        return accept(invoke(retry_payload))
