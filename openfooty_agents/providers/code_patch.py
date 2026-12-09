"""Strict, non-executing contract for model-proposed unified diffs."""
from __future__ import annotations
from dataclasses import dataclass
import json
import re
from typing import Iterable
_DIFF_HEADER = re.compile(r"^diff --git a/(.+) b/(.+)$", re.MULTILINE)
_FORBIDDEN_PARTS = {".git", "secrets", "credentials"}
_FORBIDDEN_NAMES = {".env", ".env.local", ".env.production", "id_rsa", "id_ed25519"}
_MAX_PATCH_BYTES = 64_000
_MAX_SUMMARY = 2_000
_MAX_TEST_DESCRIPTIONS = 20
_MAX_TEST_DESCRIPTION_CHARS = 1_000
_MAX_TEST_DESCRIPTION_BYTES = 8_000
@dataclass(frozen=True)
class CodePatchProposal:
    summary: str
    patch: str
    tests: tuple[str, ...]
class PatchProposalError(ValueError):
    """The model response is not a safe, scoped patch proposal."""
def _safe_path(path: str) -> bool:
    if not path or path.startswith(("/", "\\")) or "\\" in path:
        return False
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    if any(part in _FORBIDDEN_PARTS for part in parts):
        return False
    if parts[-1] in _FORBIDDEN_NAMES or parts[-1].startswith(".env."):
        return False
    if any(part.startswith(".") and part != ".github" for part in parts):
        return False
    return True
def parse_patch_proposal(raw: str, allowed_paths: Iterable[str]) -> CodePatchProposal:
    """Parse strict JSON and ensure every diff path is explicitly allowlisted."""
    if not isinstance(raw, str) or not raw.strip():
        raise PatchProposalError("Model response is empty")
    try:
        payload = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        raise PatchProposalError("Model response must be one JSON object") from None
    if not isinstance(payload, dict) or set(payload) != {"summary", "patch", "tests"}:
        raise PatchProposalError("Proposal must contain exactly summary, patch and tests")
    summary, patch, tests = payload["summary"], payload["patch"], payload["tests"]
    if not isinstance(summary, str) or not summary.strip() or len(summary) > _MAX_SUMMARY:
        raise PatchProposalError("Proposal summary is invalid")
    if not isinstance(patch, str) or not patch.strip():
        raise PatchProposalError("A unified diff is required")
    if len(patch.encode("utf-8")) > _MAX_PATCH_BYTES:
        raise PatchProposalError("Patch exceeds the size limit")
    if "\x00" in patch or "GIT binary patch" in patch or "new file mode 120000" in patch:
        raise PatchProposalError("Binary and symlink changes are not accepted")
    if (
        not isinstance(tests, list) or not tests
        or len(tests) > _MAX_TEST_DESCRIPTIONS
        or any(
            not isinstance(item, str) or not item.strip()
            or len(item) > _MAX_TEST_DESCRIPTION_CHARS
            for item in tests
        )
        or sum(len(item.encode("utf-8")) for item in tests) > _MAX_TEST_DESCRIPTION_BYTES
    ):
        raise PatchProposalError("Tests must be a bounded list of non-empty descriptions")
    allowlist = set(allowed_paths)
    if not allowlist or any(not _safe_path(path) for path in allowlist):
        raise PatchProposalError("Task path allowlist is invalid")
    headers = _DIFF_HEADER.findall(patch)
    if not headers:
        raise PatchProposalError("Patch contains no standard unified diff file headers")
    touched: set[str] = set()
    file_markers = re.findall(r"^(---|\+\+\+) (.+)$", patch, re.MULTILINE)
    if len(file_markers) != 2 * len(headers):
        raise PatchProposalError("Every file diff must have exactly one old/new path marker pair")
    for index, (old_path, new_path) in enumerate(headers):
        old_marker, new_marker = file_markers[index * 2][1], file_markers[index * 2 + 1][1]
        if new_marker == "/dev/null":
            raise PatchProposalError("File deletion proposals are not accepted")
        expected_old = "/dev/null" if old_marker == "/dev/null" else "a/" + old_path
        if old_marker != expected_old or new_marker != "b/" + new_path:
            raise PatchProposalError("Diff path markers do not match the declared file path")
        if old_path != new_path:
            raise PatchProposalError("Renames and cross-path changes are not accepted")
        if not _safe_path(new_path) or new_path not in allowlist:
            raise PatchProposalError("Patch touches a path outside the task allowlist")
        touched.add(new_path)
    if len(touched) != len(headers):
        raise PatchProposalError("Duplicate or ambiguous file headers are not accepted")
    if re.search(r"^\+\+\+ /dev/null$", patch, re.MULTILINE):
        raise PatchProposalError("File deletion proposals are not accepted")
    return CodePatchProposal(summary.strip(), patch, tuple(tests))
