#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Executable Worktree Clean-State & Drift Audit Gate.

Enforces SRE Law #1: Prose/markdown is non-enforcing; every invariant must be
enforced by executable checks returning strict POSIX exit codes:
- Exit 0: Clean worktree or all modified/untracked files explicitly allowlisted.
- Exit 1: Unallowlisted dirty or untracked paths detected (policy breach).
- Exit 2: Invalid arguments/schema, nonexistent path, or command/IO failure (fail-closed).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import fnmatch
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple


def parse_utc_timestamp(ts: str) -> datetime:
    """Parses ISO-8601 UTC timestamp string into a timezone-aware UTC datetime.

    Raises:
        ValueError: If timestamp is malformed, lacks timezone, or is not UTC.
    """
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"Invalid timestamp string: {ts!r}")

    normalized = ts.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
    except Exception as exc:
        raise ValueError(f"Malformed ISO-8601 timestamp {ts!r}: {exc}") from exc

    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must include explicit timezone (+00:00 UTC), got naive: {ts!r}")

    utc_dt = dt.astimezone(timezone.utc)
    if utc_dt.utcoffset() != timezone.utc.utcoffset(utc_dt):
        raise ValueError(f"Timestamp must be UTC (+00:00), got offset {utc_dt.utcoffset()}")

    return utc_dt


@dataclass(frozen=True)
class DirtyFileEntry:
    """Status record for a single modified or untracked file."""

    path: str
    status_code: str
    allowlisted: bool


@dataclass(frozen=True)
class WorktreeGuardReport:
    """Deterministic autopsy report for worktree clean-state audit."""

    root: str
    clean: bool
    passed: bool
    exit_code: int
    decision: str
    timestamp_utc: str
    total_dirty_files: int
    unallowlisted_files: List[str] = field(default_factory=list)
    allowlisted_files: List[str] = field(default_factory=list)
    entries: List[Dict[str, Any]] = field(default_factory=list)
    details: List[str] = field(default_factory=list)


def is_path_allowlisted(rel_path: str, allow_patterns: List[str]) -> bool:
    """Determines whether a relative file path matches any allowlist pattern."""
    normalized = rel_path.strip().lstrip("./")
    for pat in allow_patterns:
        cleaned_pat = pat.strip().lstrip("./")
        if not cleaned_pat:
            continue
        if normalized == cleaned_pat:
            return True
        if fnmatch.fnmatch(normalized, cleaned_pat):
            return True
        if fnmatch.fnmatch(os.path.basename(normalized), cleaned_pat):
            return True
        # Prefix matching for directory patterns
        cleaned_dir = cleaned_pat.rstrip("/") + "/"
        if normalized.startswith(cleaned_dir):
            return True
    return False


def probe_git_status(root: Path) -> List[Tuple[str, str]]:
    """Runs git status --porcelain in root and returns parsed status entries.

    Raises:
        RuntimeError: If git command fails or root is not a git repository.
    """
    cmd = ["git", "status", "--porcelain=v1", "-uall"]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"git binary not found in PATH: {exc}") from exc
    except Exception as exc:
        raise RuntimeError(f"Failed to execute git subprocess: {exc}") from exc

    if proc.returncode != 0:
        err_msg = proc.stderr.strip() or proc.stdout.strip()
        raise RuntimeError(f"git status command failed (exit code {proc.returncode}): {err_msg}")

    entries: List[Tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        if len(line) < 3:
            continue
        status_code = line[:2].strip()
        rel_path = line[3:].strip()
        # Handle renames: 'R  orig -> new'
        if " -> " in rel_path:
            rel_path = rel_path.split(" -> ")[1].strip()
        # Strip git quotes if present
        if rel_path.startswith('"') and rel_path.endswith('"'):
            rel_path = rel_path[1:-1]
        entries.append((status_code, rel_path))

    return entries


def evaluate_worktree(
    root: Path,
    allow_paths: Optional[List[str]] = None,
    now_utc: Optional[datetime] = None,
) -> WorktreeGuardReport:
    """Evaluates workspace clean-state against deterministic invariants.

    Args:
        root: Workspace root directory.
        allow_paths: List of allowed dirty/untracked path patterns.
        now_utc: Explicit timezone-aware UTC datetime.

    Returns:
        WorktreeGuardReport with exit_code 0 or 1.

    Raises:
        ValueError: If now_utc is invalid/naive or root is not a valid directory.
        RuntimeError: If git execution fails (fail-closed).
    """
    if now_utc is None:
        raise ValueError("now_utc is mandatory and cannot be None")
    if not isinstance(now_utc, datetime):
        raise ValueError(f"now_utc must be a datetime instance, got {type(now_utc).__name__}")
    if now_utc.tzinfo is None or now_utc.utcoffset() != timezone.utc.utcoffset(now_utc):
        raise ValueError(f"now_utc must be explicit timezone-aware UTC (+00:00), got {now_utc}")

    resolved_root = root.resolve()
    if not resolved_root.is_dir():
        raise ValueError(f"Workspace root does not exist or is not a directory: {resolved_root}")

    patterns = allow_paths or []
    git_entries = probe_git_status(resolved_root)

    total_dirty = len(git_entries)
    unallowlisted: List[str] = []
    allowlisted: List[str] = []
    records: List[Dict[str, Any]] = []

    for status_code, rel_path in git_entries:
        allowed = is_path_allowlisted(rel_path, patterns)
        entry = DirtyFileEntry(path=rel_path, status_code=status_code, allowlisted=allowed)
        records.append(asdict(entry))
        if allowed:
            allowlisted.append(rel_path)
        else:
            unallowlisted.append(rel_path)

    timestamp_iso = now_utc.isoformat()
    if total_dirty == 0:
        return WorktreeGuardReport(
            root=str(resolved_root),
            clean=True,
            passed=True,
            exit_code=0,
            decision="WORKTREE_CLEAN",
            timestamp_utc=timestamp_iso,
            total_dirty_files=0,
            unallowlisted_files=[],
            allowlisted_files=[],
            entries=[],
            details=["Zero modified or untracked files detected in repository."],
        )

    if not unallowlisted:
        return WorktreeGuardReport(
            root=str(resolved_root),
            clean=False,
            passed=True,
            exit_code=0,
            decision="WORKTREE_ALLOWLISTED",
            timestamp_utc=timestamp_iso,
            total_dirty_files=total_dirty,
            unallowlisted_files=[],
            allowlisted_files=allowlisted,
            entries=records,
            details=[f"All {total_dirty} modified/untracked files match explicit allowlist."],
        )

    return WorktreeGuardReport(
        root=str(resolved_root),
        clean=False,
        passed=False,
        exit_code=1,
        decision="DIRTY_WORKTREE_BREACH",
        timestamp_utc=timestamp_iso,
        total_dirty_files=total_dirty,
        unallowlisted_files=unallowlisted,
        allowlisted_files=allowlisted,
        entries=records,
        details=[
            f"Detected {len(unallowlisted)} unallowlisted dirty/untracked files out of {total_dirty} total."
        ],
    )


def build_parser() -> argparse.ArgumentParser:
    """Constructs deterministic CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="worktree_guard",
        description="Deterministic Google SRE Worktree Clean-State Gate",
    )
    parser.add_argument(
        "--root",
        type=str,
        default=".",
        help="Repository root directory to inspect (default: current directory)",
    )
    parser.add_argument(
        "--allow-path",
        action="append",
        dest="allow_paths",
        default=[],
        help="Path or glob pattern permitted to remain dirty/untracked (repeatable)",
    )
    parser.add_argument(
        "--now",
        type=str,
        default=None,
        help="Explicit ISO-8601 UTC timestamp (+00:00 UTC)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON autopsy report",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """Deterministic CLI entrypoint returning POSIX exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    # Validate timestamp
    try:
        now_utc = parse_utc_timestamp(args.now) if args.now else datetime.now(timezone.utc)
    except Exception as exc:
        sys.stderr.write(f"Error parsing --now: {exc}\n")
        return 2

    # Validate root path and evaluate
    try:
        root_path = Path(args.root)
        report = evaluate_worktree(
            root=root_path,
            allow_paths=args.allow_paths,
            now_utc=now_utc,
        )
    except Exception as exc:
        sys.stderr.write(f"Worktree Guard Fail-Closed: {exc}\n")
        if args.json:
            error_payload = {
                "root": str(args.root),
                "clean": False,
                "passed": False,
                "exit_code": 2,
                "decision": "EXECUTION_ERROR",
                "timestamp_utc": now_utc.isoformat(),
                "error": str(exc),
            }
            print(json.dumps(error_payload, indent=2))
        return 2

    if args.json:
        print(json.dumps(asdict(report), indent=2))
    else:
        symbol = "🟢 WORKTREE CLEAN" if report.passed else "❌ WORKTREE DIRTY BREACH"
        print(f"[WORKTREE-GUARD] {symbol} · Exit Code: {report.exit_code}")
        print(f"  • Root: {report.root} | Timestamp: {report.timestamp_utc}")
        print(f"  • Decision: {report.decision}")
        print(f"  • Total Dirty Files: {report.total_dirty_files}")
        if report.allowlisted_files:
            print(f"  • Allowlisted Files ({len(report.allowlisted_files)}):")
            for f in report.allowlisted_files:
                print(f"     ✓ {f}")
        if report.unallowlisted_files:
            print(f"  • Unallowlisted Dirty Files ({len(report.unallowlisted_files)}):")
            for f in report.unallowlisted_files:
                print(f"     ✗ {f}")
        if report.details:
            print("  • Diagnostic Details:")
            for d in report.details:
                print(f"     - {d}")

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
