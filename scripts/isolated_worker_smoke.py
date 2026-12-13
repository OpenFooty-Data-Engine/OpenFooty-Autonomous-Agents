"""Actual Docker smoke test for the disposable patch worker."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile

from openfooty_agents.execution.isolated_worker import run_isolated_patch
from openfooty_agents.providers.code_patch import parse_patch_proposal


def run(*argv: str, cwd: Path) -> str:
    result = subprocess.run(
        argv, cwd=cwd, check=True, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )
    return result.stdout.strip()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="openfooty-worker-smoke-") as temp:
        checkout = Path(temp) / "checkout"
        checkout.mkdir()
        (checkout / "src").mkdir()
        source = checkout / "src" / "sample.py"
        source.write_text("VALUE = 1\n", encoding="utf-8")
        run("git", "init", "-q", cwd=checkout)
        run("git", "add", "src/sample.py", cwd=checkout)
        run("git", "-c", "user.name=OpenFooty Smoke", "-c",
            "user.email=smoke@example.invalid", "commit", "-qm", "base", cwd=checkout)
        base_sha = run("git", "rev-parse", "HEAD", cwd=checkout)
        proposal = parse_patch_proposal(json.dumps({
            "summary": "Change the sample value",
            "patch": (
                "diff --git a/src/sample.py b/src/sample.py\n"
                "--- a/src/sample.py\n"
                "+++ b/src/sample.py\n"
                "@@ -1 +1 @@\n"
                "-VALUE = 1\n"
                "+VALUE = 2\n"
            ),
            "tests": ["The configured smoke assertion passes"],
        }), ["src/sample.py"])
        result = run_isolated_patch(
            proposal,
            checkout=checkout,
            expected_base_sha=base_sha,
            allowed_paths=("src/sample.py",),
            trusted_test_commands=((
                "python", "-c",
                "from pathlib import Path; assert Path('src/sample.py').read_text() == 'VALUE = 2\\n'",
            ),),
            image="openfooty-agent-executor:ci",
            container_timeout_seconds=60,
        )
        if not result.success:
            raise SystemExit(f"isolated worker rejected smoke patch: {result.failure}")
        if result.base_sha != base_sha:
            raise SystemExit("isolated worker attested the wrong base SHA")
        if result.changed_paths != ("src/sample.py",):
            raise SystemExit("isolated worker attested the wrong changed-path set")
        if not result.patch_sha256 or not result.result_tree_sha:
            raise SystemExit("isolated worker omitted required execution attestations")
        print("isolated Docker worker smoke test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
