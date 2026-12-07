#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Sponge & ResultStore Test Flight Recorder (Google Canonical Invariant).

Maintains a deterministic persistent DuckDB ledger of all unit and integration test
executions across the monorepo, providing instant telemetry for flaky tests, regression
analysis, and historical execution stats.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional
import uuid

import duckdb
from base.cl import find_repo_root

DEFAULT_SPONGE_DB_REL = Path(".agents") / "telemetry" / "sponge.duckdb"


def get_sponge_db_path(repo_root: Optional[str | Path] = None) -> Path:
    """Returns canonical path to sponge.duckdb database file."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    db_path = root / DEFAULT_SPONGE_DB_REL
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return db_path


def init_sponge_db(db_path: Optional[Path] = None, repo_root: Optional[str | Path] = None) -> Path:
    """Initializes DuckDB test flight recorder schema idempotently."""
    path = db_path or get_sponge_db_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)

    con = duckdb.connect(str(path))
    try:
        con.execute("""
            CREATE TABLE IF NOT EXISTS test_runs (
                run_id VARCHAR,
                test_name VARCHAR,
                status VARCHAR,
                duration_ms DOUBLE,
                exit_code INTEGER,
                git_commit_sha VARCHAR,
                cl_id VARCHAR,
                error_message VARCHAR,
                timestamp_iso VARCHAR
            )
        """)
    finally:
        con.close()
    return path


def record_test_result(
    test_name: str,
    status: str,
    duration_ms: float,
    exit_code: int = 0,
    git_commit_sha: Optional[str] = None,
    cl_id: Optional[str] = None,
    error_message: Optional[str] = None,
    run_id: Optional[str] = None,
    db_path: Optional[Path] = None,
    repo_root: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Records an individual test execution into the Sponge persistent ledger."""
    path = init_sponge_db(db_path, repo_root=repo_root)
    rid = run_id or str(uuid.uuid4())
    ts = datetime.now(timezone.utc).isoformat()
    sha = git_commit_sha or "UNKNOWN"
    cid = cl_id or "MASTER"
    err = error_message or ""

    con = duckdb.connect(str(path))
    try:
        con.execute(
            """
            INSERT INTO test_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (rid, test_name, status.upper(), duration_ms, exit_code, sha, cid, err, ts),
        )
    finally:
        con.close()

    return {
        "run_id": rid,
        "test_name": test_name,
        "status": status.upper(),
        "duration_ms": duration_ms,
        "exit_code": exit_code,
        "git_commit_sha": sha,
        "cl_id": cid,
        "timestamp_iso": ts,
    }


def get_test_history(
    test_name: Optional[str] = None,
    limit: int = 50,
    db_path: Optional[Path] = None,
    repo_root: Optional[str | Path] = None,
) -> List[Dict[str, Any]]:
    """Retrieves chronological test execution history."""
    path = init_sponge_db(db_path, repo_root=repo_root)
    con = duckdb.connect(str(path))
    try:
        if test_name:
            df = con.execute(
                """
                SELECT run_id, test_name, status, duration_ms, exit_code, git_commit_sha, cl_id, timestamp_iso
                FROM test_runs
                WHERE test_name = ?
                ORDER BY timestamp_iso DESC
                LIMIT ?
                """,
                (test_name, limit),
            ).fetchall()
        else:
            df = con.execute(
                """
                SELECT run_id, test_name, status, duration_ms, exit_code, git_commit_sha, cl_id, timestamp_iso
                FROM test_runs
                ORDER BY timestamp_iso DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        results = []
        for row in df:
            results.append({
                "run_id": row[0],
                "test_name": row[1],
                "status": row[2],
                "duration_ms": row[3],
                "exit_code": row[4],
                "git_commit_sha": row[5],
                "cl_id": row[6],
                "timestamp_iso": row[7],
            })
        return results
    finally:
        con.close()


def get_flaky_tests(
    min_runs: int = 3,
    threshold: float = 0.1,
    db_path: Optional[Path] = None,
    repo_root: Optional[str | Path] = None,
) -> List[Dict[str, Any]]:
    """Identifies flaky tests having both passes and failures across recent runs."""
    path = init_sponge_db(db_path, repo_root=repo_root)
    con = duckdb.connect(str(path))
    try:
        query = """
            SELECT 
                test_name,
                COUNT(*) as total_runs,
                SUM(CASE WHEN status = 'PASSED' THEN 1 ELSE 0 END) as passes,
                SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) as failures,
                ROUND(AVG(duration_ms), 2) as avg_duration_ms
            FROM test_runs
            GROUP BY test_name
            HAVING COUNT(*) >= ?
        """
        rows = con.execute(query, (min_runs,)).fetchall()
        flaky = []
        for r in rows:
            name, total, passes, fails, avg_dur = r
            if passes > 0 and fails > 0:
                failure_rate = fails / total
                if failure_rate >= threshold:
                    flaky.append({
                        "test_name": name,
                        "total_runs": total,
                        "passes": passes,
                        "failures": fails,
                        "failure_rate": round(failure_rate, 3),
                        "avg_duration_ms": avg_dur,
                    })
        return sorted(flaky, key=lambda x: x["failure_rate"], reverse=True)
    finally:
        con.close()


def get_test_stats(
    db_path: Optional[Path] = None,
    repo_root: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Returns high-level summary metrics from the Sponge test ledger."""
    path = init_sponge_db(db_path, repo_root=repo_root)
    con = duckdb.connect(str(path))
    try:
        row = con.execute("""
            SELECT 
                COUNT(*) as total_runs,
                SUM(CASE WHEN status = 'PASSED' THEN 1 ELSE 0 END) as total_passed,
                SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) as total_failed,
                COUNT(DISTINCT test_name) as unique_tests,
                COALESCE(ROUND(AVG(duration_ms), 2), 0.0) as avg_duration_ms
            FROM test_runs
        """).fetchone()

        total_runs = row[0] or 0
        total_passed = row[1] or 0
        total_failed = row[2] or 0
        unique_tests = row[3] or 0
        avg_dur = row[4] or 0.0

        pass_rate = round((total_passed / total_runs * 100), 2) if total_runs > 0 else 100.0

        return {
            "total_runs": total_runs,
            "total_passed": total_passed,
            "total_failed": total_failed,
            "unique_tests": unique_tests,
            "pass_rate_percent": pass_rate,
            "avg_duration_ms": avg_dur,
            "db_path": str(path),
        }
    finally:
        con.close()
