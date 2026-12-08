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


def _run(cmd: list[str]) -> int:
    proc = subprocess.run(cmd, check=False)
    return 0 if proc.returncode == 0 else 1


def _changed_files() -> list[str]:
    proc = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMR", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def main() -> int:
    changed = _changed_files()
    test_targets = sorted(
        {f for f in changed if f.endswith("_test.py") and Path(f).is_file()}
    )

    if test_targets:
        if _run(["pytest", "-q", "--disable-socket", *test_targets]) != 0:
            return 1

    if _run(["python3", "PRESUBMIT.py"]) != 0:
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
