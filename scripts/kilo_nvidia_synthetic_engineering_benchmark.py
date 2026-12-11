#!/usr/bin/env python3
"""One-shot synthetic-only engineering benchmark for Kilo's NVIDIA free endpoint."""
import json
import math
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

MODEL = "nvidia/nemotron-3.5-lightning:free"
URL = "https://ai-gateway.kilo.ai/api/v1/chat/completions"
FILES = {
    "pricing.py": (
        "def apply_discount(price, discount_percent):\n"
        "    return round(price - discount_percent, 2)\n"
    )
}
PROMPT = """Make one focused change to pricing.py.
Implement percentage discounts: price * (1 - discount_percent / 100), rounded
to 2 decimals. Raise ValueError unless price is a finite non-negative int/float
and discount_percent is a finite int/float from 0 to 100 inclusive. Reject
booleans (they are ints in Python). Keep the function name and signature.
Return ONLY a unified git diff changing pricing.py, with no fences or prose.

Current pricing.py:
""" + FILES["pricing.py"]


def fail(message):
    print("FAIL: " + message, flush=True)
    raise SystemExit(1)


def normalize_patch_output(value):
    """Accept a raw diff or one complete Markdown diff fence; reject malformed fences."""
    if not isinstance(value, str):
        raise TypeError("completion message content must be a string")
    candidate = value.strip()
    if candidate.startswith("```"):
        lines = candidate.splitlines()
        if len(lines) < 3 or lines[0].strip() != "```diff" or lines[-1].strip() != "```":
            raise ValueError("malformed or unsupported fenced diff")
        patch = "\n".join(lines[1:-1]).strip()
        if not patch:
            raise ValueError("fenced diff is empty")
        return patch, True
    return candidate, False


def main():
    body = {
        "model": MODEL,
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": 4096,
        "temperature": 0,
        "reasoning": {"enabled": False, "effort": "none"},
    }
    request = Request(
        URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    started = time.monotonic()
    print("Requesting pinned synthetic coding task from", MODEL, flush=True)
    try:
        with urlopen(request, timeout=180) as response:
            raw = response.read()
    except HTTPError as exc:
        detail = exc.read(240).decode("utf-8", "replace").replace("\n", " ")[:200]
        fail(f"HTTP {exc.code}; response={detail}; no retry")
    except TimeoutError:
        fail(f"request timed out after {time.monotonic() - started:.1f}s; no retry")
    except URLError as exc:
        reason = getattr(exc, "reason", exc)
        fail(f"network error {type(reason).__name__}: {str(reason)[:180]}; no retry")

    elapsed = time.monotonic() - started
    try:
        data = json.loads(raw)
        choice = data["choices"][0]
        message = choice["message"]
        raw_patch = message["content"]
        patch, is_fenced = normalize_patch_output(raw_patch)
        finish_reason = choice.get("finish_reason")
        actual_model = data.get("model")
    except (json.JSONDecodeError, AttributeError, KeyError, IndexError, TypeError) as exc:
        preview = raw[:160].decode("utf-8", "replace").replace("\n", " ")[:160]
        fail(f"invalid completion JSON/shape after {elapsed:.1f}s: {type(exc).__name__}; preview={preview}")

    usage = data.get("usage") or {}
    print(
        "Model:", actual_model,
        "elapsed_seconds:", round(elapsed, 1),
        "finish_reason:", finish_reason,
        "usage:", usage,
        "patch_format:", "single fenced diff" if is_fenced else "raw diff",
        "patch_preview:", repr((patch or "")[:240]),
        flush=True,
    )
    if actual_model and actual_model != MODEL:
        fail("model mismatch")
    if finish_reason not in (None, "stop"):
        fail("abnormal finish reason")
    if not isinstance(patch, str) or len(patch) > 12000 or not patch.startswith("diff --git "):
        fail("missing/oversized unified diff")

    headers = re.findall(r"^diff --git a/(.+?) b/(.+?)$", patch, re.M)
    paths = {path for pair in headers for path in pair}
    if len(headers) != 1 or paths != {"pricing.py"}:
        fail("patch must change exactly pricing.py")

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        for name, source in FILES.items():
            (root / name).write_text(source, encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.name", "Synthetic Test"], cwd=root, check=True)
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(["git", "commit", "-qm", "fixture"], cwd=root, check=True)
        check = subprocess.run(
            ["git", "apply", "--check", "-"], cwd=root, input=patch,
            text=True, capture_output=True,
        )
        if check.returncode:
            fail("patch does not apply: " + check.stderr[:400])
        subprocess.run(["git", "apply", "-"], cwd=root, input=patch, text=True, check=True)

        tests = """import math
import unittest
from pricing import apply_discount

class PricingTests(unittest.TestCase):
    def test_percentage_math(self):
        self.assertEqual(apply_discount(100, 15), 85)
        self.assertEqual(apply_discount(19.99, 10), 17.99)

    def test_boundaries(self):
        self.assertEqual(apply_discount(10, 0), 10)
        self.assertEqual(apply_discount(10, 100), 0)

    def test_invalid_prices(self):
        for value in (-1, math.nan, math.inf, -math.inf, True, "10", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                apply_discount(value, 10)

    def test_invalid_discounts(self):
        for value in (-1, 100.1, math.nan, math.inf, -math.inf, True, "10", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                apply_discount(10, value)

if __name__ == "__main__":
    unittest.main(verbosity=2)
"""
        (root / "test_benchmark.py").write_text(tests, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "-v", "test_benchmark"],
            cwd=root, text=True, capture_output=True, timeout=15,
            env={"PATH": "/usr/bin:/bin"},
        )
        print(result.stdout[-3000:])
        print(result.stderr[-3000:])
        if result.returncode:
            fail("synthetic engineering tests failed")
    print("PASS: applicable one-file patch; all synthetic contract tests passed.")


if __name__ == "__main__":
    main()
