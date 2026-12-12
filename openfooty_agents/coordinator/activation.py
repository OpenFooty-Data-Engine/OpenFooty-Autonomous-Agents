"""Compare the recorded activation decision with the live repository variables.

The owner switch lives in repository Actions variables, outside version
control. `config/activation.json` records the decision that was reviewed in a
pull request. Neither is authoritative on its own: this module reports where
they disagree so a stale switch or a stale document is visible in the cycle log
instead of being inferred from whether a job happened to run.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

_TRUTHY = {"true": True, "1": True, "yes": True, "on": True}
_FALSY = {"false": False, "0": False, "no": False, "off": False, "": False}


@dataclass(frozen=True)
class ActivationState:
    recorded_at: str
    rationale: str
    switches: Mapping[str, bool]
    variables: Mapping[str, str]


def load_activation(path: Path) -> ActivationState:
    """Load and validate the recorded activation decision."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("version") != "activation-v1":
        raise ValueError("activation record has an unsupported version")
    switches = {
        name: raw.get(name)
        for name in ("production_dispatch", "review_repair")
    }
    if any(not isinstance(value, bool) for value in switches.values()):
        raise ValueError("activation switches must be booleans")
    variables = raw.get("variables")
    if not isinstance(variables, dict) or not variables:
        raise ValueError("activation record must map variables to switches")
    for variable, switch in variables.items():
        if not isinstance(variable, str) or not variable:
            raise ValueError("activation variable names must be non-empty strings")
        if switch not in switches:
            raise ValueError(f"activation variable {variable} maps to an unknown switch")
    return ActivationState(
        recorded_at=str(raw.get("recorded_at", "")),
        rationale=str(raw.get("rationale", "")),
        switches=switches,
        variables=variables,
    )


def _parse_switch(value: str) -> bool | None:
    normalized = (value or "").strip().lower()
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    return None


def activation_discrepancies(
    state: ActivationState, environ: Mapping[str, str]
) -> tuple[str, ...]:
    """Return one fixed description per variable that disagrees with the record.

    A variable set to an unrecognised value counts as a discrepancy: the cycle
    gate treats anything other than 'true' as disabled, so a typo silently
    disables a lane that the record says is on.
    """
    discrepancies = []
    for variable, switch in sorted(state.variables.items()):
        expected = state.switches[switch]
        actual = _parse_switch(environ.get(variable, ""))
        if actual is None:
            discrepancies.append(f"{variable}=unrecognised_value")
        elif actual != expected:
            discrepancies.append(
                f"{variable}={'true' if actual else 'false'}"
                f"_expected_{'true' if expected else 'false'}"
            )
    return tuple(discrepancies)


def describe(state: ActivationState, environ: Mapping[str, str]) -> dict:
    """Return a log-safe summary: variable names and boolean states only."""
    return {
        "recorded_at": state.recorded_at,
        "switches": dict(sorted(state.switches.items())),
        "variables": {
            variable: _parse_switch(environ.get(variable, ""))
            for variable in sorted(state.variables)
        },
        "discrepancies": list(activation_discrepancies(state, environ)),
    }
