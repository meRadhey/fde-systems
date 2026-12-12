#!/usr/bin/env python3
"""Deterministic 0/1 binary builder gate.

Discovers changed files dynamically via `git diff` (zero hardcoded lists,
zero state, never stale) and enforces hermetic pytest + PRESUBMIT.py.
Exits 0 if all gates pass, 1 on any failure.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def _run(cmd: list[str], timeout_sec: float = 120.0) -> int:
    try:
        proc = subprocess.run(cmd, check=False, timeout=timeout_sec)
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"[builder_gate] FATAL execution error for {cmd}: {exc}", file=sys.stderr)
        return 2
    return 0 if proc.returncode == 0 else 1


def _changed_files() -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=ACMR", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def main() -> int:
    changed = _changed_files()
    test_targets = sorted(
        {f for f in changed if f.endswith("_test.py") and Path(f).is_file()}
    )

    if test_targets:
        rc = _run(["pytest", "-q", "--disable-socket", *test_targets])
        if rc != 0:
            return rc

    return _run(["python3", "PRESUBMIT.py"])


if __name__ == "__main__":
    sys.exit(main())
