#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""production/culprit_finder.py · Deterministic Git Bisect + Sponge DuckDB Culprit Finder.

Integrates `.agents/telemetry/sponge.duckdb` test flight recorder history with
`git bisect` to isolate the exact commit SHA introducing a regression.

Exit Codes:
  0: Culprit identified (or dry-run resolved good/bad SHAs cleanly).
  1: Bisect execution failed.
  2: Missing good/bad commit SHAs or invalid CLI arguments.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

from base.sponge import get_sponge_db_path, init_sponge_db

_FIRST_BAD_RE = re.compile(r"([0-9a-f]{7,40}) is the first bad commit", re.IGNORECASE)


@dataclass
class CulpritReport:
    """Structured culprit-finder verdict."""

    exit_code: int
    test_name: Optional[str]
    good_sha: Optional[str]
    bad_sha: Optional[str]
    culprit_sha: Optional[str] = None
    culprit_author: Optional[str] = None
    culprit_subject: Optional[str] = None
    changed_files: List[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _default_runner(cmd: List[str], cwd: Optional[Path] = None, timeout: float = 120.0) -> Any:
    return subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def query_sponge_failures(
    test_name: Optional[str] = None,
    limit: int = 50,
    db_path: Optional[Path] = None,
    repo_root: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Queries sponge.duckdb test_runs table for FAILED test executions."""
    import duckdb

    path = init_sponge_db(db_path=db_path or get_sponge_db_path(repo_root), repo_root=repo_root)
    con = duckdb.connect(str(path))
    try:
        if test_name:
            rows = con.execute(
                """
                SELECT run_id, test_name, status, duration_ms, exit_code, git_commit_sha, cl_id, error_message, timestamp_iso
                FROM test_runs
                WHERE test_name = ? AND UPPER(status) = 'FAILED'
                ORDER BY timestamp_iso DESC
                LIMIT ?
                """,
                (test_name, limit),
            ).fetchall()
        else:
            rows = con.execute(
                """
                SELECT run_id, test_name, status, duration_ms, exit_code, git_commit_sha, cl_id, error_message, timestamp_iso
                FROM test_runs
                WHERE UPPER(status) = 'FAILED'
                ORDER BY timestamp_iso DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "run_id": r[0],
                "test_name": r[1],
                "status": r[2],
                "duration_ms": r[3],
                "exit_code": r[4],
                "git_commit_sha": r[5],
                "cl_id": r[6],
                "error_message": r[7],
                "timestamp_iso": r[8],
            }
            for r in rows
        ]
    finally:
        con.close()


def infer_good_bad_commits(
    test_name: Optional[str] = None,
    db_path: Optional[Path] = None,
    repo_root: Optional[Path] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Infers (good_sha, bad_sha) from chronological Sponge DuckDB test runs."""
    import duckdb

    path = init_sponge_db(db_path=db_path or get_sponge_db_path(repo_root), repo_root=repo_root)
    con = duckdb.connect(str(path))
    try:
        if test_name:
            rows = con.execute(
                """
                SELECT status, git_commit_sha
                FROM test_runs
                WHERE test_name = ?
                  AND git_commit_sha IS NOT NULL
                  AND git_commit_sha != ''
                  AND UPPER(git_commit_sha) != 'UNKNOWN'
                ORDER BY timestamp_iso DESC
                """,
                (test_name,),
            ).fetchall()
        else:
            rows = con.execute(
                """
                SELECT status, git_commit_sha
                FROM test_runs
                WHERE git_commit_sha IS NOT NULL
                  AND git_commit_sha != ''
                  AND UPPER(git_commit_sha) != 'UNKNOWN'
                ORDER BY timestamp_iso DESC
                """
            ).fetchall()
    finally:
        con.close()

    good_sha: Optional[str] = None
    bad_sha: Optional[str] = None
    for status, sha in rows:
        norm = str(status or "").upper()
        if norm == "FAILED" and bad_sha is None:
            bad_sha = str(sha)
        elif norm == "PASSED" and good_sha is None:
            good_sha = str(sha)
        if good_sha and bad_sha:
            break
    return good_sha, bad_sha


def run_git_bisect(
    good_sha: str,
    bad_sha: str,
    test_cmd: str,
    repo_root: Optional[Path] = None,
    cmd_runner: Optional[Callable[..., Any]] = None,
    test_name: Optional[str] = None,
) -> CulpritReport:
    """Executes deterministic git bisect start/run/reset to identify the first bad commit."""
    root = (repo_root or Path.cwd()).resolve()
    runner = cmd_runner or _default_runner

    try:
        start_res = runner(["git", "bisect", "start", bad_sha, good_sha], cwd=root)
        if getattr(start_res, "returncode", 1) != 0:
            err = (getattr(start_res, "stderr", "") or getattr(start_res, "stdout", "")).strip()
            return CulpritReport(
                exit_code=1,
                test_name=test_name,
                good_sha=good_sha,
                bad_sha=bad_sha,
                reason=f"git bisect start failed: {err}",
            )

        run_res = runner(["git", "bisect", "run", "sh", "-c", test_cmd], cwd=root)
        combined = f"{getattr(run_res, 'stdout', '')}\n{getattr(run_res, 'stderr', '')}"
        match = _FIRST_BAD_RE.search(combined)
        if not match:
            return CulpritReport(
                exit_code=1,
                test_name=test_name,
                good_sha=good_sha,
                bad_sha=bad_sha,
                reason=f"git bisect did not identify a first bad commit: {combined.strip()[:400]}",
            )

        culprit_sha = match.group(1)
        show_res = runner(
            ["git", "show", "--name-only", "--pretty=format:%H|%an|%s", culprit_sha],
            cwd=root,
        )
        author: Optional[str] = None
        subject: Optional[str] = None
        changed_files: List[str] = []
        if getattr(show_res, "returncode", 1) == 0:
            lines = [ln.strip() for ln in (getattr(show_res, "stdout", "") or "").splitlines() if ln.strip()]
            if lines:
                parts = lines[0].split("|", 2)
                if len(parts) == 3:
                    culprit_sha = parts[0] or culprit_sha
                    author = parts[1]
                    subject = parts[2]
                changed_files = lines[1:]

        return CulpritReport(
            exit_code=0,
            test_name=test_name,
            good_sha=good_sha,
            bad_sha=bad_sha,
            culprit_sha=culprit_sha,
            culprit_author=author,
            culprit_subject=subject,
            changed_files=changed_files,
            reason=f"Identified culprit commit {culprit_sha}",
        )
    finally:
        try:
            runner(["git", "bisect", "reset"], cwd=root)
        except Exception:
            pass


def find_culprit(
    test_name: Optional[str] = None,
    good_sha: Optional[str] = None,
    bad_sha: Optional[str] = None,
    test_cmd: Optional[str] = None,
    db_path: Optional[Path] = None,
    repo_root: Optional[Path] = None,
    cmd_runner: Optional[Callable[..., Any]] = None,
    dry_run: bool = False,
) -> CulpritReport:
    """Combines Sponge DuckDB failure telemetry with git bisect to locate culprit commit."""
    root = (repo_root or Path.cwd()).resolve()
    inferred_good, inferred_bad = infer_good_bad_commits(
        test_name=test_name,
        db_path=db_path,
        repo_root=root,
    )
    eff_good = good_sha or inferred_good
    eff_bad = bad_sha or inferred_bad

    if not eff_good or not eff_bad:
        return CulpritReport(
            exit_code=2,
            test_name=test_name,
            good_sha=eff_good,
            bad_sha=eff_bad,
            reason="Missing good_sha or bad_sha (not enough Sponge history and not provided via CLI)",
        )

    eff_cmd = test_cmd or (
        f"pytest {test_name} --disable-socket -q" if test_name else "python3 PRESUBMIT.py"
    )
    if dry_run:
        return CulpritReport(
            exit_code=0,
            test_name=test_name,
            good_sha=eff_good,
            bad_sha=eff_bad,
            reason=f"Dry-run ready: git bisect start {eff_bad} {eff_good} && git bisect run {eff_cmd}",
        )

    return run_git_bisect(
        good_sha=eff_good,
        bad_sha=eff_bad,
        test_cmd=eff_cmd,
        repo_root=root,
        cmd_runner=cmd_runner,
        test_name=test_name,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic Git Bisect + Sponge DuckDB Culprit Finder")
    parser.add_argument("--test-name", type=str, default=None, help="Target test path/name in Sponge")
    parser.add_argument("--good", type=str, default=None, help="Known good commit SHA")
    parser.add_argument("--bad", type=str, default=None, help="Known bad commit SHA")
    parser.add_argument("--cmd", type=str, default=None, help="Test command for git bisect run")
    parser.add_argument("--db-path", type=str, default=None, help="Path to sponge.duckdb")
    parser.add_argument("--repo-root", type=str, default=None, help="Repository root path")
    parser.add_argument("--dry-run", action="store_true", help="Resolve good/bad SHAs without mutating git state")
    parser.add_argument("--json", action="store_true", help="Emit JSON verdict")
    args = parser.parse_args(argv)

    root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    db_p = Path(args.db_path).resolve() if args.db_path else None
    report = find_culprit(
        test_name=args.test_name,
        good_sha=args.good,
        bad_sha=args.bad,
        test_cmd=args.cmd,
        db_path=db_p,
        repo_root=root,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        badge = "🟢 CULPRIT FOUND" if report.exit_code == 0 else "❌ CULPRIT_FINDER_FAILED"
        print(f"[CULPRIT-FINDER] {badge} (exit={report.exit_code}) | {report.reason}")
        if report.culprit_sha:
            print(f"  • SHA: {report.culprit_sha} | Author: {report.culprit_author} | {report.culprit_subject}")
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
