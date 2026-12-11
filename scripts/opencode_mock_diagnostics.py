#!/usr/bin/env python3
"""Trusted host-side sanitizer for disposable OpenCode process diagnostics."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

MAX_TAIL = 4000
_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,})\b"),
    re.compile(r"(?i)\bBearer\s+[^\s,;]+"),
    re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|password|secret|token)\s*[:=]\s*[^\s,;]+"),
    re.compile(r"(?i)(https?://[^/\s:@]+:[^@/\s]+@)"),
)
_PATH_PATTERN = re.compile(r"(?<![A-Za-z0-9])/(?:home|root|workspace|tmp|runner|var/tmp)/[^\s,;]+")
_URL_QUERY = re.compile(r"(https?://[^\s?]+)\?[^\s]+")


def sanitize_tail(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    allowed = re.compile(
        r"(?i)(error|failed|failure|exception|fatal|timeout|timed out|provider|"
        r"model|config|unsupported|invalid|cannot|unable|denied|refused|exit code|status)"
    )
    lines = [line.strip() for line in value.splitlines() if allowed.search(line)]
    safe = "\n".join(lines)[-MAX_TAIL:]
    for pattern in _SECRET_PATTERNS:
        safe = pattern.sub("[REDACTED]", safe)
    safe = _PATH_PATTERN.sub("[PATH]", safe)
    safe = _URL_QUERY.sub(r"\1?[REDACTED]", safe)
    safe = "".join(ch if ch in "\n\t" or 32 <= ord(ch) < 127 else " " for ch in safe)
    return safe[-MAX_TAIL:]


def sanitize_report(report_path: Path, stdout_path: Path, stderr_path: Path) -> dict[str, Any]:
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(report, dict):
        raise ValueError("acceptance_report_must_be_object")
    stdout = stdout_path.read_bytes() if stdout_path.is_file() else b""
    stderr = stderr_path.read_bytes() if stderr_path.is_file() else b""
    report["opencode_stdout_tail"] = sanitize_tail(stdout.decode("utf-8", "replace"))
    report["opencode_stderr_tail"] = sanitize_tail(stderr.decode("utf-8", "replace"))
    report["diagnostics_sanitized"] = True
    report_path.write_text(json.dumps(report, sort_keys=True) + "\n", encoding="utf-8")
    # Raw streams are ephemeral and are deleted before report publication/upload.
    stdout_path.unlink(missing_ok=True)
    stderr_path.unlink(missing_ok=True)
    return report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--stdout", required=True, type=Path)
    parser.add_argument("--stderr", required=True, type=Path)
    args = parser.parse_args()
    report = sanitize_report(args.report, args.stdout, args.stderr)
    print(json.dumps({
        "diagnostics_sanitized": report["diagnostics_sanitized"],
        "stdout_diagnostic_chars": len(report["opencode_stdout_tail"]),
        "stderr_diagnostic_chars": len(report["opencode_stderr_tail"]),
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
