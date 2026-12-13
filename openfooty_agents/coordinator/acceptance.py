"""Declared acceptance contracts: what a task asked for, checked without a model.

A trusted test command proves a test runs, not that the requested test exists. A
patch can append `def test_x(self): assert True` and pass. Until now that gap was
closed by one hardcoded validator keyed to a single work item, which meant every
other task had no semantic check at all while the code read as though it had one.

A contract is data, declared in the owner-maintained runtime policy next to the
repository's trusted test commands:

    "acceptance_contracts": {
      "<item_id>": {
        "target_paths": ["tests/test_agent_sandbox.py"],
        "require_added_tests": ["test_json_round_trip_preserves_nested_data"],
        "preserve_tests": ["test_sandbox_is_ready_for_controlled_agent_work"],
        "require_fragments": {
          "test_json_round_trip_preserves_nested_data": [
            "json.dumps(data, sort_keys=True)",
            "json.loads(encoded)",
            "self.assertEqual(decoded, data)"
          ]
        },
        "require_module_imports": ["json"]
      }
    }

Everything here is deterministic. Nothing in it grades prose: a work item whose
acceptance criteria cannot be expressed this way simply declares no contract, and
the executor runs no semantic check for it rather than pretending to.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

CONTRACT_KEYS = frozenset({
    "target_paths", "require_added_tests", "preserve_tests",
    "require_fragments", "require_module_imports",
})


class AcceptanceContractError(ValueError):
    """A declared contract is malformed; the policy must not run."""


@dataclass(frozen=True)
class AcceptanceContract:
    item_id: str
    target_paths: tuple[str, ...]
    require_added_tests: tuple[str, ...] = ()
    preserve_tests: tuple[str, ...] = ()
    require_fragments: tuple[tuple[str, tuple[str, ...]], ...] = ()
    require_module_imports: tuple[str, ...] = ()

    def fragments_for(self, test_name: str) -> tuple[str, ...]:
        for name, fragments in self.require_fragments:
            if name == test_name:
                return fragments
        return ()


def _strings(value: Any, field: str, *, allow_empty: bool) -> tuple[str, ...]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise AcceptanceContractError(f"{field} must be a list of non-empty strings")
    if len(value) != len(set(value)):
        raise AcceptanceContractError(f"{field} must not repeat an entry")
    if not allow_empty and not value:
        raise AcceptanceContractError(f"{field} must not be empty")
    return tuple(value)


def parse_acceptance_contract(item_id: str, raw: Any) -> AcceptanceContract:
    if not isinstance(item_id, str) or not item_id.strip():
        raise AcceptanceContractError("An acceptance contract needs a work item id")
    if not isinstance(raw, dict) or set(raw) - CONTRACT_KEYS:
        raise AcceptanceContractError(f"Acceptance contract for {item_id} has unknown fields")
    target_paths = _strings(raw.get("target_paths"), "target_paths", allow_empty=False)
    require_added_tests = _strings(raw.get("require_added_tests", []), "require_added_tests", allow_empty=True)
    preserve_tests = _strings(raw.get("preserve_tests", []), "preserve_tests", allow_empty=True)
    require_module_imports = _strings(raw.get("require_module_imports", []), "require_module_imports", allow_empty=True)
    fragments = raw.get("require_fragments", {})
    if not isinstance(fragments, dict):
        raise AcceptanceContractError("require_fragments must map a test name to fragments")
    parsed_fragments = []
    for name, values in fragments.items():
        if name not in require_added_tests:
            raise AcceptanceContractError(
                "require_fragments may only describe a test listed in require_added_tests",
            )
        parsed_fragments.append((name, _strings(values, f"require_fragments[{name}]", allow_empty=False)))
    if not (require_added_tests or preserve_tests or require_module_imports):
        raise AcceptanceContractError(
            f"Acceptance contract for {item_id} declares nothing to check",
        )
    return AcceptanceContract(
        item_id=item_id,
        target_paths=target_paths,
        require_added_tests=require_added_tests,
        preserve_tests=preserve_tests,
        require_fragments=tuple(parsed_fragments),
        require_module_imports=require_module_imports,
    )


def load_acceptance_contracts(repository_policy: Mapping[str, Any]) -> dict[str, AcceptanceContract]:
    """Parse every declared contract; a malformed one blocks the repository."""
    declared = repository_policy.get("acceptance_contracts", {})
    if not isinstance(declared, dict):
        raise AcceptanceContractError("acceptance_contracts must be an object keyed by work item id")
    return {
        item_id: parse_acceptance_contract(item_id, raw)
        for item_id, raw in declared.items()
    }


def select_acceptance_contract(
    contracts: Mapping[str, AcceptanceContract], work_items: Iterable[Any],
) -> AcceptanceContract | None:
    """The contract for the task's work items, or None when none is declared.

    None means "this task declared no contract", which is not the same as "the
    task passed a check". The executor runs no semantic validation in that case.
    """
    matches = [
        contracts[item.item_id] for item in work_items
        if getattr(item, "item_id", None) in contracts
    ]
    if len(matches) > 1:
        raise AcceptanceContractError(
            "A task may declare at most one acceptance contract across its work items",
        )
    return matches[0] if matches else None


def _test_methods(source: str) -> dict[str, tuple[str, ast.AST]]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, TypeError):
        raise AcceptanceContractError("A contracted file must be valid Python") from None
    found: dict[str, tuple[str, ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for child in node.body:
                if (
                    isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and child.name.startswith("test_")
                ):
                    found.setdefault(child.name, (ast.get_source_segment(source, child) or "", child))
    return found


def _is_trivial_assertion(node: ast.AST) -> bool:
    """An assertion that cannot fail: every operand is a literal.

    `self.assertTrue(True)` and `assert True` prove nothing, so a test built from
    them does not satisfy a contract that asks for a test.
    """
    if isinstance(node, ast.Assert):
        return isinstance(node.test, ast.Constant)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if not node.func.attr.startswith("assert"):
            return False
        operands = list(node.args) + [keyword.value for keyword in node.keywords]
        return bool(operands) and all(isinstance(item, ast.Constant) for item in operands)
    return False


def _has_real_assertion(node: ast.AST) -> bool:
    return any(
        not _is_trivial_assertion(child)
        for child in ast.walk(node)
        if isinstance(child, (ast.Assert, ast.Call))
        and (isinstance(child, ast.Assert) or (
            isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
            and child.func.attr.startswith("assert")
        ))
    )


def _module_imports(source: str) -> set[str]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, TypeError):
        return set()
    return {
        alias.name for node in tree.body if isinstance(node, ast.Import) for alias in node.names
    }


def validate_acceptance(
    contract: AcceptanceContract,
    original_files: Mapping[str, str],
    changed_files: Mapping[str, str],
) -> tuple[bool, str]:
    """Check one patch against the declared contract. Returns (ok, reason)."""
    if not changed_files:
        return False, "acceptance_no_changes"
    out_of_scope = sorted(set(changed_files) - set(contract.target_paths))
    if out_of_scope:
        return False, f"acceptance_path_out_of_scope:{','.join(out_of_scope)}"
    missing_target = sorted(set(contract.target_paths) - set(original_files))
    if missing_target:
        return False, f"acceptance_target_unknown:{','.join(missing_target)}"

    for path in contract.target_paths:
        before = _test_methods(original_files.get(path, ""))
        after = _test_methods(changed_files.get(path, original_files.get(path, "")))
        for name in contract.require_added_tests:
            if name in before:
                return False, f"acceptance_test_not_new:{name}"
            if name not in after:
                return False, f"acceptance_test_not_added:{name}"
            segment, node = after[name]
            if not _has_real_assertion(node):
                return False, f"acceptance_test_has_no_real_assertion:{name}"
            for fragment in contract.fragments_for(name):
                if fragment not in segment:
                    return False, f"acceptance_test_missing_fragment:{name}:{fragment}"
        for name in contract.preserve_tests:
            if name in before and after.get(name, ("", None))[0] != before[name][0]:
                return False, f"acceptance_preserved_test_changed:{name}"
        for module in contract.require_module_imports:
            if module not in _module_imports(changed_files.get(path, original_files.get(path, ""))):
                return False, f"acceptance_import_missing:{module}"
    return True, "acceptance_contract_satisfied"


def acceptance_repair_feedback(contract: AcceptanceContract) -> str:
    """Tell the model what the contract demands, generated from the contract itself."""
    parts = [
        "The patch must satisfy this declared acceptance contract:",
        "- change only these paths: " + ", ".join(contract.target_paths) + ".",
    ]
    for name in contract.require_added_tests:
        parts.append(f"- add a new test method named {name} with a real assertion.")
        for fragment in contract.fragments_for(name):
            parts.append(f"  it must contain: {fragment}")
    for name in contract.preserve_tests:
        parts.append(f"- leave the existing test {name} byte-for-byte unchanged.")
    for module in contract.require_module_imports:
        parts.append(f"- import {module} at module level.")
    parts.append(
        "Return a complete unified diff against the exact supplied file, with exact "
        "context and hunk counts. Do not weaken or bypass any acceptance check.",
    )
    return "\n".join(parts)


def contract_diagnostic(contract: AcceptanceContract) -> dict:
    return {
        "item_id": contract.item_id,
        "target_paths": list(contract.target_paths),
        "require_added_tests": list(contract.require_added_tests),
        "preserve_tests": list(contract.preserve_tests),
        "require_module_imports": list(contract.require_module_imports),
    }


__all__ = [
    "AcceptanceContract",
    "AcceptanceContractError",
    "CONTRACT_KEYS",
    "acceptance_repair_feedback",
    "contract_diagnostic",
    "load_acceptance_contracts",
    "parse_acceptance_contract",
    "select_acceptance_contract",
    "validate_acceptance",
]
