#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for Sponge ResultStore test flight recorder."""

from pathlib import Path
import pytest
import tempfile

from base.sponge import (
    get_flaky_tests,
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
