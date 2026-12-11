#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for Sponge ResultStore test flight recorder."""

import concurrent.futures
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

import duckdb
import pytest

from base.locks import file_lock
from base.sponge import (
    flush_sponge_queue,
    get_flaky_tests,
    get_sponge_db_path,
    get_sponge_queue_path,
    get_test_history,
    get_test_stats,
    init_sponge_db,
    record_test_result,
)


@pytest.fixture
def temp_sponge_db():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "sponge_test.duckdb"
        yield db_path


def test_init_sponge_db(temp_sponge_db):
    p = init_sponge_db(temp_sponge_db)
    assert p.is_file()
    assert p == temp_sponge_db


def test_record_and_get_history(temp_sponge_db):
    rec = record_test_result(
        test_name="services/vqlake/vqlake_test.py::test_create_invoice",
        status="PASSED",
        duration_ms=42.5,
        exit_code=0,
        git_commit_sha="abcdef1",
        cl_id="CL_123",
        db_path=temp_sponge_db,
    )
    assert rec["status"] == "PASSED"
    assert rec["duration_ms"] == 42.5

    history = get_test_history(db_path=temp_sponge_db)
    assert len(history) == 1
    assert history[0]["test_name"] == "services/vqlake/vqlake_test.py::test_create_invoice"
    assert history[0]["status"] == "PASSED"


def test_flaky_test_detection(temp_sponge_db):
    # Test A: 2 passes, 1 fail -> flaky
    record_test_result("test_flaky", "PASSED", 10.0, db_path=temp_sponge_db)
    record_test_result("test_flaky", "FAILED", 15.0, exit_code=1, db_path=temp_sponge_db)
    record_test_result("test_flaky", "PASSED", 12.0, db_path=temp_sponge_db)

    # Test B: 3 passes -> not flaky
    record_test_result("test_stable", "PASSED", 5.0, db_path=temp_sponge_db)
    record_test_result("test_stable", "PASSED", 6.0, db_path=temp_sponge_db)
    record_test_result("test_stable", "PASSED", 5.5, db_path=temp_sponge_db)

    flaky = get_flaky_tests(min_runs=3, threshold=0.1, db_path=temp_sponge_db)
    assert len(flaky) == 1
    assert flaky[0]["test_name"] == "test_flaky"
    assert flaky[0]["failures"] == 1
    assert flaky[0]["passes"] == 2
    assert flaky[0]["failure_rate"] == 0.333


def test_get_test_stats(temp_sponge_db):
    record_test_result("t1", "PASSED", 10.0, db_path=temp_sponge_db)
    record_test_result("t2", "FAILED", 20.0, exit_code=1, db_path=temp_sponge_db)

    stats = get_test_stats(temp_sponge_db)
    assert stats["total_runs"] == 2
    assert stats["total_passed"] == 1
    assert stats["total_failed"] == 1
    assert stats["unique_tests"] == 2
    assert stats["pass_rate_percent"] == 50.0
    assert stats["avg_duration_ms"] == 15.0


def test_record_falls_back_to_queue_when_posix_lock_held(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    db_path = get_sponge_db_path(repo_root=root)
    queue_path = get_sponge_queue_path(repo_root=root)
    lock_path = Path(f"{db_path}.lock")

    with file_lock(str(lock_path), blocking=True):
        rec = record_test_result(
            test_name="base/sponge_test.py::test_locked",
            status="PASSED",
            duration_ms=11.5,
            exit_code=0,
            git_commit_sha="deadbeef",
            cl_id="CL_LOCKED",
            repo_root=root,
        )
        assert rec["queued"] is True
        assert queue_path.is_file()
        lines = [json.loads(ln) for ln in queue_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(lines) == 1
        assert lines[0]["test_name"] == "base/sponge_test.py::test_locked"
        assert lines[0]["cl_id"] == "CL_LOCKED"

    flushed = flush_sponge_queue(repo_root=root)
    assert flushed == 1
    assert not queue_path.exists()

    history = get_test_history(repo_root=root)
    assert len(history) == 1
    assert history[0]["test_name"] == "base/sponge_test.py::test_locked"
    assert history[0]["git_commit_sha"] == "deadbeef"


def test_record_falls_back_to_queue_when_duckdb_raises_lock_error(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    queue_path = get_sponge_queue_path(repo_root=root)

    with patch(
        "base.sponge.duckdb.connect",
        side_effect=duckdb.IOException("IO Error: Could not set lock on file sponge.duckdb: Conflicting lock is held"),
    ):
        rec1 = record_test_result("t_ext_1", "PASSED", 5.0, repo_root=root)
        rec2 = record_test_result("t_ext_2", "FAILED", 9.0, exit_code=1, error_message="boom", repo_root=root)

    assert rec1["queued"] is True
    assert rec2["queued"] is True
    assert queue_path.is_file()
    queued_lines = [ln for ln in queue_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(queued_lines) == 2

    flushed = flush_sponge_queue(repo_root=root)
    assert flushed == 2
    assert not queue_path.exists()

    stats = get_test_stats(repo_root=root)
    assert stats["total_runs"] == 2
    assert stats["total_passed"] == 1
    assert stats["total_failed"] == 1


def test_flush_sponge_queue_preserves_records_if_duckdb_still_locked(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    queue_path = get_sponge_queue_path(repo_root=root)

    assert flush_sponge_queue(repo_root=root) == 0

    with patch(
        "base.sponge.duckdb.connect",
        side_effect=duckdb.IOException("Conflicting lock is held in PID 99999"),
    ):
        record_test_result("t_preserve", "PASSED", 3.0, repo_root=root)
        flushed_while_locked = flush_sponge_queue(repo_root=root)

    assert flushed_while_locked == 0
    assert queue_path.is_file()
    assert len([ln for ln in queue_path.read_text(encoding="utf-8").splitlines() if ln.strip()]) == 1

    flushed_after = flush_sponge_queue(repo_root=root)
    assert flushed_after == 1
    assert not queue_path.exists()
    assert len(get_test_history(repo_root=root)) == 1


def test_read_queries_auto_flush_queued_records(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    db_path = get_sponge_db_path(repo_root=root)
    lock_path = Path(f"{db_path}.lock")

    with file_lock(str(lock_path), blocking=True):
        record_test_result("t_autoflush", "PASSED", 7.5, repo_root=root)

    history = get_test_history(repo_root=root)
    assert len(history) == 1
    assert history[0]["test_name"] == "t_autoflush"


def test_concurrent_record_test_result_eliminates_lock_contention(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    total_writes = 16

    def _worker(idx: int):
        return record_test_result(
            test_name=f"worker_test_{idx}",
            status="PASSED" if idx % 2 == 0 else "FAILED",
            duration_ms=float(idx + 1),
            exit_code=0 if idx % 2 == 0 else 1,
            repo_root=root,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(total_writes)))

    assert len(results) == total_writes
    flush_sponge_queue(repo_root=root)
    stats = get_test_stats(repo_root=root)
    assert stats["total_runs"] == total_writes
    assert stats["unique_tests"] == total_writes
