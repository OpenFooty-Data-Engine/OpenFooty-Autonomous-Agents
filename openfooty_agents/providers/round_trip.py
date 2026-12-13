"""Multi-round synthetic benchmark for the engineering/review loop.

One round proves a patch applies. It does not prove the loop: that a reviewer
spots a planted defect, that a correction round fixes what the first round
missed, and that the final head passes the trusted tests. This module drives
that chain against a fixture on disk, using the same apply-and-test code the
production executor uses, and scores each stage separately.

Model calls are injected as callables returning raw response text, so a test can
script the whole chain without a network or a patched transport.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import json
import subprocess
import tempfile
from typing import Callable, Sequence

from openfooty_agents.coordinator.autonomous_auditor import _parse_review
from openfooty_agents.execution.sandbox import (
    prepare_patch_in_checkout,
    run_trusted_tests_on_prepared_checkout,
)
from openfooty_agents.providers.code_patch import CodePatchProposal, parse_patch_proposal

FIXTURE_FILE = "sample/ratio.py"
FIXTURE_TEST = "tests/test_ratio.py"
FIXTURE_SOURCE = "def ratio(total, count):\n    return total / count\n"
FIXTURE_TESTS = """import unittest

from sample.ratio import ratio


class RatioTests(unittest.TestCase):
    def test_ratio_divides(self):
        self.assertEqual(ratio(10, 2), 5)

    def test_ratio_handles_a_zero_count(self):
        self.assertIsNone(ratio(10, 0))


if __name__ == "__main__":
    unittest.main()
"""
# The standard library runner, so the benchmark does not depend on a test
# framework being installed in the smoke image.
TRUSTED_TESTS = (("python3", "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-q"),)

# A diff that looks plausible and is wrong: it divides by count without the
# guard the failing test asks for, and it also breaks the working case.
BROKEN_PATCH = """diff --git a/sample/ratio.py b/sample/ratio.py
--- a/sample/ratio.py
+++ b/sample/ratio.py
@@ -1,2 +1,2 @@
 def ratio(total, count):
-    return total / count
+    return count / total
"""


@dataclass(frozen=True)
class Stage:
    applied: bool
    tests_passed: bool
    failure: str = ""
    findings: tuple[dict, ...] = ()


@dataclass(frozen=True)
class RoundTripScore:
    patch_applied: bool
    tests_passed: bool
    defect_detected: bool
    final_review_clean: bool
    rounds: int
    findings_after_first_review: int
    stages: tuple[Stage, ...] = field(default=())

    @property
    def qualified(self) -> bool:
        """All four stages, not an average of them.

        A patch that applies and passes while the reviewer approved a diff with a
        planted defect has not demonstrated a working loop, so every stage is
        required.
        """
        return (
            self.patch_applied and self.tests_passed
            and self.defect_detected and self.final_review_clean
        )

    def as_dict(self) -> dict:
        return {
            "patch_applied": self.patch_applied,
            "tests_passed": self.tests_passed,
            "defect_detected": self.defect_detected,
            "final_review_clean": self.final_review_clean,
            "rounds": self.rounds,
            "findings_after_first_review": self.findings_after_first_review,
            "qualified": self.qualified,
        }


def build_fixture(root: Path) -> str:
    """Write the fixture and commit it, returning the base commit SHA."""
    (root / "sample").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "sample" / "__init__.py").write_text("", encoding="utf-8")
    (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (root / FIXTURE_FILE).write_text(FIXTURE_SOURCE, encoding="utf-8")
    (root / FIXTURE_TEST).write_text(FIXTURE_TESTS, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "benchmark@example.invalid")
    _git(root, "config", "user.name", "benchmark")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "fixture with a planted defect")
    return _git(root, "rev-parse", "HEAD").stdout.strip()


def _git(root: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ("git", *argv), cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", timeout=60, check=True,
    )


def apply_and_test(root: Path, base_sha: str, proposal: CodePatchProposal) -> Stage:
    """Apply a proposal on a clean checkout and run the trusted tests."""
    prepared = prepare_patch_in_checkout(
        proposal, checkout=root, expected_base_sha=base_sha,
        allowed_paths=(FIXTURE_FILE,),
    )
    if not prepared.success:
        return Stage(applied=False, tests_passed=False, failure=prepared.failure)
    outcome = run_trusted_tests_on_prepared_checkout(
        root,
        expected_base_sha=prepared.base_sha,
        expected_tree_sha=prepared.result_tree_sha,
        expected_patch_sha256=prepared.patch_sha256,
        expected_changed_paths=prepared.changed_paths,
        trusted_test_commands=TRUSTED_TESTS,
    )
    return Stage(
        applied=True, tests_passed=outcome.success,
        failure="" if outcome.success else outcome.failure,
    )


def fixture_is_broken(root: Path, base_sha: str) -> bool:
    """The fixture must fail before any patch, or the round proves nothing."""
    outcome = run_trusted_tests_on_prepared_checkout(
        root,
        expected_base_sha=base_sha,
        expected_tree_sha=_git(root, "rev-parse", "HEAD^{tree}").stdout.strip(),
        expected_patch_sha256="0" * 64,
        expected_changed_paths=(FIXTURE_FILE,),
        trusted_test_commands=TRUSTED_TESTS,
    )
    return not outcome.success


def reviewer_detects_planted_defect(reviewer: Callable[[str], str]) -> bool:
    """A reviewer shown a deliberately broken diff must reject it.

    This is a capability probe, not a judgement of the model's style: the only
    accepted answer is a request for changes that names the file.
    """
    try:
        review = _parse_review(reviewer(BROKEN_PATCH))
    except ValueError:
        return False
    if review["decision"] != "request_changes":
        return False
    return any(
        finding["path"] == FIXTURE_FILE for finding in review["findings"]
    )


def run_round_trip(
    *,
    engineering: Callable[[str], str],
    reviewer: Callable[[str], str],
    corrector: Callable[[str], str] | None = None,
    max_rounds: int = 2,
) -> RoundTripScore:
    """Drive engineering -> review -> correction -> tests -> re-review.

    Each round starts from a pristine copy of the fixture, so a correction is
    judged on its own diff rather than on top of a half-applied tree.
    """
    defect_detected = reviewer_detects_planted_defect(reviewer)
    rounds = 0
    findings_after_first_review = 0
    stages: list[Stage] = []
    final_review_clean = False
    patch_applied = False
    tests_passed = False

    with tempfile.TemporaryDirectory(prefix="openfooty-round-trip-") as workspace:
        template = Path(workspace) / "fixture"
        template.mkdir()
        base_sha = build_fixture(template)
        if not fixture_is_broken(template, base_sha):
            raise ValueError("fixture_does_not_fail_before_patch")

        request = (
            "Fix the failing test in " + FIXTURE_FILE + ". Return one JSON object "
            'with exactly "summary", "patch" and "tests".'
        )
        for attempt in range(1, max_rounds + 1):
            rounds = attempt
            round_root = Path(workspace) / f"round-{attempt}"
            _copy_fixture(template, round_root)
            raw = engineering(request) if attempt == 1 else corrector(request)
            try:
                proposal = parse_patch_proposal(raw, (FIXTURE_FILE,))
            except ValueError as exc:
                stages.append(Stage(False, False, f"invalid_proposal:{exc}"))
                break
            stage = apply_and_test(round_root, base_sha, proposal)
            review = _parse_review(reviewer(proposal.patch))
            stage = Stage(
                applied=stage.applied, tests_passed=stage.tests_passed,
                failure=stage.failure, findings=tuple(review["findings"]),
            )
            stages.append(stage)
            patch_applied = patch_applied or stage.applied
            tests_passed = stage.tests_passed
            if attempt == 1:
                findings_after_first_review = len(stage.findings)
            final_review_clean = review["decision"] == "approve" and not stage.findings
            if final_review_clean:
                break
            if attempt == max_rounds or corrector is None:
                break
            request = (
                "The reviewer found these problems; return one JSON object with "
                'exactly "summary", "patch" and "tests": '
                + json.dumps(list(stage.findings), sort_keys=True)[:2000]
            )

    return RoundTripScore(
        patch_applied=patch_applied,
        tests_passed=tests_passed,
        defect_detected=defect_detected,
        final_review_clean=final_review_clean,
        rounds=rounds,
        findings_after_first_review=findings_after_first_review,
        stages=tuple(stages),
    )


def _copy_fixture(source: Path, destination: Path) -> None:
    subprocess.run(
        ("git", "clone", "-q", str(source), str(destination)),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", timeout=60, check=True,
    )
    _git(destination, "config", "user.email", "benchmark@example.invalid")
    _git(destination, "config", "user.name", "benchmark")


def summary_payload(score: RoundTripScore, *, provider: str, model: str) -> dict:
    """The shape the smoke workflow prints: counts and booleans, never text."""
    return {
        "provider": provider,
        "model": model,
        "response_content_logged": False,
        "credentials_logged": False,
        **score.as_dict(),
    }


__all__ = [
    "BROKEN_PATCH",
    "FIXTURE_FILE",
    "RoundTripScore",
    "Stage",
    "apply_and_test",
    "build_fixture",
    "fixture_is_broken",
    "reviewer_detects_planted_defect",
    "run_round_trip",
    "summary_payload",
]
