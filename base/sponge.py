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
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
import uuid

import duckdb
from base.cl import find_repo_root
from base.locks import file_lock

DEFAULT_SPONGE_DB_REL = Path(".agents") / "telemetry" / "sponge.duckdb"
DEFAULT_SPONGE_QUEUE_REL = Path(".citc") / "sponge_queue.jsonl"
MAX_LOCK_RETRIES = 2


def get_sponge_db_path(repo_root: Optional[str | Path] = None) -> Path:
    """Returns canonical path to sponge.duckdb database file."""
    root = Path(repo_root).resolve() if repo_root else find_repo_root()
    db_path = root / DEFAULT_SPONGE_DB_REL
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return db_path


def get_sponge_queue_path(
    db_path: Optional[Path] = None,
    repo_root: Optional[str | Path] = None,
) -> Path:
    """Returns canonical path to the append-only .citc/sponge_queue.jsonl fallback queue."""
    if repo_root is not None:
        root = Path(repo_root).resolve()
        queue_path = root / DEFAULT_SPONGE_QUEUE_REL
    elif db_path is not None:
        resolved_db = Path(db_path).resolve()
        if resolved_db.parent.name == "telemetry" and resolved_db.parent.parent.name == ".agents":
            queue_path = resolved_db.parent.parent.parent / DEFAULT_SPONGE_QUEUE_REL
        else:
            queue_path = resolved_db.parent / DEFAULT_SPONGE_QUEUE_REL
    else:
        queue_path = find_repo_root() / DEFAULT_SPONGE_QUEUE_REL
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    return queue_path


def _get_sponge_lock_path(db_path: Path) -> Path:
    """Returns POSIX single-writer lock file path corresponding to db_path."""
    return Path(f"{db_path}.lock")


def _get_queue_lock_path(queue_path: Path) -> Path:
    """Returns POSIX lock file path guarding append/stage operations on sponge_queue.jsonl."""
    return Path(f"{queue_path}.lock")


def _is_duckdb_lock_error(exc: Exception) -> bool:
    """Returns True when exception indicates DuckDB single-writer file lock contention."""
    if isinstance(exc, BlockingIOError):
        return True
    msg = str(exc).lower()
    if isinstance(exc, duckdb.IOException) and (
        "lock" in msg or "conflicting" in msg or "could not set lock" in msg
    ):
        return True
    return "conflicting lock" in msg or "could not set lock" in msg


def _ensure_schema(con: duckdb.DuckDBPyConnection) -> None:
    """Creates test_runs schema idempotently on an open DuckDB connection."""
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


def _record_tuple(rec: Dict[str, Any]) -> Tuple[str, str, str, float, int, str, str, str, str]:
    """Converts a record dictionary into an ordered SQL parameter tuple for test_runs."""
    return (
        str(rec["run_id"]),
        str(rec["test_name"]),
        str(rec["status"]).upper(),
        float(rec["duration_ms"]),
        int(rec["exit_code"]),
        str(rec.get("git_commit_sha") or "UNKNOWN"),
        str(rec.get("cl_id") or "MASTER"),
        str(rec.get("error_message") or ""),
        str(rec["timestamp_iso"]),
    )


def _append_to_sponge_queue(record: Dict[str, Any], queue_path: Path) -> Path:
    """Appends a single test execution record to sponge_queue.jsonl under POSIX flock."""
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True) + "\n"
    with file_lock(str(_get_queue_lock_path(queue_path)), blocking=True):
        with open(queue_path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
    return queue_path


def _parse_jsonl_records(file_path: Path) -> List[Dict[str, Any]]:
    """Parses JSONL records from file_path, skipping blank or malformed lines."""
    records: List[Dict[str, Any]] = []
    if not file_path.is_file():
        return records
    for raw_line in file_path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict) and "run_id" in parsed and "test_name" in parsed:
                records.append(parsed)
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"[SPONGE] Skipping malformed queue line: {exc}\n")
    return records


def _stage_queue_to_draining(queue_path: Path, draining_path: Path) -> List[Dict[str, Any]]:
    """Atomically moves queue_path to draining_path under queue lock and parses records."""
    with file_lock(str(_get_queue_lock_path(queue_path)), blocking=True):
        if queue_path.is_file():
            if draining_path.is_file():
                existing = draining_path.read_text(encoding="utf-8")
                incoming = queue_path.read_text(encoding="utf-8")
                draining_path.write_text(existing + incoming, encoding="utf-8")
                queue_path.unlink(missing_ok=True)
            else:
                os.replace(queue_path, draining_path)
        if not draining_path.is_file():
            return []
        records = _parse_jsonl_records(draining_path)
        if not records:
            draining_path.unlink(missing_ok=True)
        return records


def _restore_draining_to_queue(
    records: List[Dict[str, Any]],
    queue_path: Path,
    draining_path: Path,
) -> None:
    """Restores un-flushed draining records back to queue_path without dropping newer lines."""
    with file_lock(str(_get_queue_lock_path(queue_path)), blocking=True):
        newer_text = queue_path.read_text(encoding="utf-8") if queue_path.is_file() else ""
        restored_lines = "".join(json.dumps(rec, sort_keys=True) + "\n" for rec in records)
        tmp_path = Path(f"{queue_path}.restore.{os.getpid()}")
        queue_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(restored_lines + newer_text, encoding="utf-8")
        os.replace(tmp_path, queue_path)
        draining_path.unlink(missing_ok=True)


def _flush_with_open_connection(con: duckdb.DuckDBPyConnection, queue_path: Path) -> int:
    """Drains queued JSONL records into an already-open DuckDB connection."""
    draining_path = Path(f"{queue_path}.draining")
    if not queue_path.is_file() and not draining_path.is_file():
        return 0
    records = _stage_queue_to_draining(queue_path, draining_path)
    if not records:
        return 0
    try:
        con.executemany(
            "INSERT INTO test_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [_record_tuple(rec) for rec in records],
        )
    except Exception:
        _restore_draining_to_queue(records, queue_path, draining_path)
        raise
    draining_path.unlink(missing_ok=True)
    return len(records)


def _flush_under_db_lock(target_db: Path, target_queue: Path) -> int:
    """Stages and inserts queued JSONL records while caller holds the DB POSIX lock."""
    draining_path = Path(f"{target_queue}.draining")
    records = _stage_queue_to_draining(target_queue, draining_path)
    if not records:
        return 0
    target_db.parent.mkdir(parents=True, exist_ok=True)
    try:
        con = duckdb.connect(str(target_db))
        try:
            _ensure_schema(con)
            con.executemany(
                "INSERT INTO test_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [_record_tuple(rec) for rec in records],
            )
        finally:
            con.close()
    except Exception as exc:
        _restore_draining_to_queue(records, target_queue, draining_path)
        if _is_duckdb_lock_error(exc):
            return 0
        raise
    draining_path.unlink(missing_ok=True)
    return len(records)


def flush_sponge_queue(
    db_path: Optional[Path] = None,
    repo_root: Optional[str | Path] = None,
    queue_path: Optional[Path] = None,
) -> int:
    """Drains .citc/sponge_queue.jsonl into sponge.duckdb under a single-writer POSIX lock."""
    target_db = Path(db_path) if db_path else get_sponge_db_path(repo_root)
    target_queue = Path(queue_path) if queue_path else get_sponge_queue_path(
        db_path=target_db,
        repo_root=repo_root,
    )
    draining_path = Path(f"{target_queue}.draining")
    if not target_queue.is_file() and not draining_path.is_file():
        return 0

    with file_lock(str(_get_sponge_lock_path(target_db)), blocking=True):
        return _flush_under_db_lock(target_db, target_queue)


def _try_flush_queue_nonblocking(target_db: Path, target_queue: Path) -> int:
    """Opportunistically flushes queued records if the single-writer POSIX lock is free."""
    draining_path = Path(f"{target_queue}.draining")
    if not target_queue.is_file() and not draining_path.is_file():
        return 0
    try:
        with file_lock(str(_get_sponge_lock_path(target_db)), blocking=False):
            return _flush_under_db_lock(target_db, target_queue)
    except BlockingIOError:
        return 0


def _connect_locked_for_read(path: Path) -> duckdb.DuckDBPyConnection:
    """Connects to DuckDB with bounded MAX_LOCK_RETRIES=2 backoff for transient external locks."""
    last_exc: Optional[Exception] = None
    for attempt in range(MAX_LOCK_RETRIES + 1):
        try:
            con = duckdb.connect(str(path))
            _ensure_schema(con)
            return con
        except Exception as exc:
            last_exc = exc
            if _is_duckdb_lock_error(exc) and attempt < MAX_LOCK_RETRIES:
                time.sleep(0.02 * (attempt + 1))
                continue
            raise
    raise last_exc  # pragma: no cover


def init_sponge_db(db_path: Optional[Path] = None, repo_root: Optional[str | Path] = None) -> Path:
    """Initializes DuckDB test flight recorder schema idempotently under POSIX lock."""
    path = Path(db_path) if db_path else get_sponge_db_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)

    with file_lock(str(_get_sponge_lock_path(path)), blocking=True):
        con = duckdb.connect(str(path))
        try:
            _ensure_schema(con)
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
    """Records a test execution into DuckDB, queueing to .citc/sponge_queue.jsonl if locked."""
    path = Path(db_path) if db_path else get_sponge_db_path(repo_root)
    queue_path = get_sponge_queue_path(db_path=path, repo_root=repo_root)
    rid = run_id or str(uuid.uuid4())
    ts = datetime.now(timezone.utc).isoformat()
    sha = git_commit_sha or "UNKNOWN"
    cid = cl_id or "MASTER"
    err = error_message or ""
    normalized_status = status.upper()

    record = {
        "run_id": rid,
        "test_name": test_name,
        "status": normalized_status,
        "duration_ms": duration_ms,
        "exit_code": exit_code,
        "git_commit_sha": sha,
        "cl_id": cid,
        "error_message": err,
        "timestamp_iso": ts,
    }
    response = {
        "run_id": rid,
        "test_name": test_name,
        "status": normalized_status,
        "duration_ms": duration_ms,
        "exit_code": exit_code,
        "git_commit_sha": sha,
        "cl_id": cid,
        "timestamp_iso": ts,
    }

    try:
        with file_lock(str(_get_sponge_lock_path(path)), blocking=False):
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                con = duckdb.connect(str(path))
                try:
                    _ensure_schema(con)
                    _flush_with_open_connection(con, queue_path)
                    con.execute(
                        "INSERT INTO test_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        _record_tuple(record),
                    )
                finally:
                    con.close()
                response["queued"] = False
                return response
            except Exception as exc:
                if _is_duckdb_lock_error(exc):
                    _append_to_sponge_queue(record, queue_path)
                    response["queued"] = True
                    response["queue_path"] = str(queue_path)
                    return response
                raise
    except BlockingIOError:
        _append_to_sponge_queue(record, queue_path)
        response["queued"] = True
        response["queue_path"] = str(queue_path)
        return response


def get_test_history(
    test_name: Optional[str] = None,
    limit: int = 50,
    db_path: Optional[Path] = None,
    repo_root: Optional[str | Path] = None,
) -> List[Dict[str, Any]]:
    """Retrieves chronological test execution history."""
    path = Path(db_path) if db_path else get_sponge_db_path(repo_root)
    queue_path = get_sponge_queue_path(db_path=path, repo_root=repo_root)
    _try_flush_queue_nonblocking(path, queue_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    with file_lock(str(_get_sponge_lock_path(path)), blocking=True):
        con = _connect_locked_for_read(path)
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
    path = Path(db_path) if db_path else get_sponge_db_path(repo_root)
    queue_path = get_sponge_queue_path(db_path=path, repo_root=repo_root)
    _try_flush_queue_nonblocking(path, queue_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    with file_lock(str(_get_sponge_lock_path(path)), blocking=True):
        con = _connect_locked_for_read(path)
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
    path = Path(db_path) if db_path else get_sponge_db_path(repo_root)
    queue_path = get_sponge_queue_path(db_path=path, repo_root=repo_root)
    _try_flush_queue_nonblocking(path, queue_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    with file_lock(str(_get_sponge_lock_path(path)), blocking=True):
        con = _connect_locked_for_read(path)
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


import re

_PII_PATTERNS = (
    re.compile(r"xox[baprs]-[A-Za-z0-9-]+"),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    re.compile(r"(?i)(?:sk-|ghp_|AIza)[A-Za-z0-9_-]{12,}"),
)


def redact_pii(text: str) -> str:
    """Redact Slack/API tokens and email PII before writing receipts or logs."""
    out = text
    for pat in _PII_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out
