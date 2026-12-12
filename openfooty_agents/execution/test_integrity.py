"""Reject patches that make a test suite weaker while claiming to fix it.

A review finding can be satisfied by deleting the code under review, and a
generated patch can add an assertion that cannot fail. Both pass a test run and
both leave the repository worse. This module compares the test files before and
after a patch and reports only fixed codes, so the coordinator can fail closed
and feed a non-content reason back into its bounded repair.
"""
from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass
from typing import Mapping

TEST_METHOD_REMOVED = "test_method_removed"
ASSERTIONS_REDUCED = "assertions_reduced"
TAUTOLOGICAL_ASSERTION = "tautological_assertion"
TEST_SKIPPED = "test_skipped"

_TAUTOLOGY_MESSAGES = {
    TEST_METHOD_REMOVED: "A test method present before the patch is gone; restore it instead of deleting the evidence.",
    ASSERTIONS_REDUCED: "The patch leaves fewer assertions than it found; a fix must not remove coverage.",
    TAUTOLOGICAL_ASSERTION: "The patch adds an assertion that cannot fail; assert the observed value.",
    TEST_SKIPPED: "The patch skips a test; a fix must not disable a check.",
}
_CONSTANT_NODES = (ast.Constant, ast.Name, ast.List, ast.Tuple, ast.Dict, ast.Set)
_SKIP_NAMES = {"skip", "skipIf", "skipUnless", "expectedFailure"}


@dataclass(frozen=True)
class Violation:
    path: str
    code: str

    def message(self) -> str:
        return _TAUTOLOGY_MESSAGES[self.code]


def is_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return "tests/" in f"/{path}" or name.startswith("test_") or name.endswith("_test.py")


def _parse(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    except SyntaxError:
        return None


def _test_methods(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    methods = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            methods[node.name] = node
    return methods


def _assertions(tree: ast.Module) -> list[ast.Call]:
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if isinstance(name, str) and (name.startswith("assert") or name in {"fail", "assertRaises"}):
            found.append(node)
    return found


def _is_constant(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_constant(item) for item in node.elts)
    if isinstance(node, ast.Dict):
        return all(item is None or _is_constant(item) for item in node.keys) and all(
            _is_constant(value) for value in node.values
        )
    return False


def _literal_identity(node: ast.AST) -> str:
    return ast.dump(node)


def _is_tautological(call: ast.Call) -> bool:
    """True when the assertion's outcome is decided by its literals alone."""
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    args = [arg for arg in call.args if not isinstance(arg, ast.Starred)]
    if name in {"assertTrue", "assertFalse"}:
        return len(args) == 1 and _is_constant(args[0])
    if name in {"assertEqual", "assertIs", "assertNotEqual", "assertIsNot"}:
        if len(args) == 2 and _is_constant(args[0]) and _is_constant(args[1]):
            return _literal_identity(args[0]) == _literal_identity(args[1])
        return False
    if name == "assertIsNone":
        return len(args) == 1 and _is_constant(args[0]) and not isinstance(args[0], ast.Constant)
    return False


def _skipped(tree: ast.Module) -> set[str]:
    skipped = set()
    for name, node in _test_methods(tree).items():
        for decorator in node.decorator_list:
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            if isinstance(target, ast.Attribute) and target.attr in _SKIP_NAMES:
                skipped.add(name)
        for inner in ast.walk(node):
            if isinstance(inner, ast.Call):
                func = inner.func
                attr = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if attr == "skipTest":
                    skipped.add(name)
    return skipped


def _added_assertions(before: ast.Module, after: ast.Module) -> list[ast.Call]:
    """Assertions in the new tree with no structurally identical counterpart before."""
    remaining = Counter(ast.dump(call) for call in _assertions(before))
    added = []
    for call in _assertions(after):
        key = ast.dump(call)
        if remaining[key]:
            remaining[key] -= 1
        else:
            added.append(call)
    return added


def assess_test_integrity(
    before: Mapping[str, str], after: Mapping[str, str]
) -> tuple[Violation, ...]:
    """Compare test files before and after a patch.

    Only files that exist in both revisions can lose coverage; a newly created
    test file cannot. Files that do not parse are left to the trusted test run,
    which fails on a syntax error anyway.
    """
    violations = []
    for path in sorted(set(after) & set(before)):
        if not is_test_path(path):
            continue
        old_tree = _parse(before[path])
        new_tree = _parse(after[path])
        if old_tree is None or new_tree is None:
            continue
        old_methods, new_methods = _test_methods(old_tree), _test_methods(new_tree)
        if set(old_methods) - set(new_methods):
            violations.append(Violation(path, TEST_METHOD_REMOVED))
            continue
        if len(_assertions(new_tree)) < len(_assertions(old_tree)):
            violations.append(Violation(path, ASSERTIONS_REDUCED))
        if _skipped(new_tree) - _skipped(old_tree):
            violations.append(Violation(path, TEST_SKIPPED))
        if any(_is_tautological(call) for call in _added_assertions(old_tree, new_tree)):
            violations.append(Violation(path, TAUTOLOGICAL_ASSERTION))
    return tuple(violations)


def summarize(violations: tuple[Violation, ...]) -> str:
    """A fixed, content-free reason for the ledger and the repair prompt."""
    codes = sorted({violation.code for violation in violations})
    return "Patch weakens test coverage (" + ", ".join(codes) + ")"
