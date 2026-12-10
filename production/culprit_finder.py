"""Deterministic Git Bisect Culprit Finder (Google TAP Culprit Finder equivalent)."""

from __future__ import annotations

import argparse
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class CulpritResult:
    exit_code: int
    culprit_sha: Optional[str]
    summary: str


def find_culprit(
    good_ref: str,
    bad_ref: str = "HEAD",
    test_cmd: str = "./bin/piper tap --fast",
    repo_root: Path = Path("."),
) -> CulpritResult:
    """Runs git bisect between good_ref and bad_ref using test_cmd, then resets."""
    try:
        start = subprocess.run(
            ["git", "bisect", "start", bad_ref, good_ref],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if start.returncode != 0:
            return CulpritResult(
                exit_code=1,
                culprit_sha=None,
                summary=start.stderr.strip() or "git bisect start failed",
            )
        run = subprocess.run(
            ["git", "bisect", "run", "sh", "-c", test_cmd],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        m = re.search(r"([0-9a-f]{7,40}) is the first bad commit", run.stdout)
        sha = m.group(1) if m else None
        return CulpritResult(
            exit_code=0 if sha else run.returncode,
            culprit_sha=sha,
            summary=run.stdout.strip().splitlines()[-1] if run.stdout.strip() else "bisect completed",
        )
    finally:
        subprocess.run(["git", "bisect", "reset"], cwd=repo_root, capture_output=True, check=False)


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic Git Bisect Culprit Finder")
    parser.add_argument("--good", required=True, help="Known good git ref/SHA")
    parser.add_argument("--bad", default="HEAD", help="Known bad git ref/SHA")
    parser.add_argument("--cmd", default="./bin/piper tap --fast", help="Test command to bisect")
    args = parser.parse_args()
    res = find_culprit(good_ref=args.good, bad_ref=args.bad, test_cmd=args.cmd)
    print(f"CULPRIT_SHA={res.culprit_sha or 'NONE'} | EXIT={res.exit_code} | {res.summary}")
    return res.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
