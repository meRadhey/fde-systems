#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic 0/1 unit tests for production.culprit_finder."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from base.sponge import init_sponge_db, record_test_result
from production.culprit_finder import (
    CulpritReport,
    find_culprit,
    infer_good_bad_commits,
    main,
    query_sponge_failures,
    run_git_bisect,
)


def _proc(returncode: int, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_query_sponge_and_infer_good_bad_commits(tmp_path: Path) -> None:
    db_path = tmp_path / ".agents" / "telemetry" / "sponge.duckdb"
    init_sponge_db(db_path=db_path)

    record_test_result(
        test_name="production/gate_runner_test.py",
        status="PASSED",
        duration_ms=42.0,
        exit_code=0,
        git_commit_sha="aaa1111",
        db_path=db_path,
    )
    record_test_result(
        test_name="production/gate_runner_test.py",
        status="FAILED",
        duration_ms=55.0,
        exit_code=1,
        git_commit_sha="bbb2222",
        error_message="AssertionError: gate blocked",
        db_path=db_path,
    )

    failures = query_sponge_failures(test_name="production/gate_runner_test.py", db_path=db_path)
    assert len(failures) == 1
    assert failures[0]["git_commit_sha"] == "bbb2222"

    good_sha, bad_sha = infer_good_bad_commits(
        test_name="production/gate_runner_test.py",
        db_path=db_path,
    )
    assert good_sha == "aaa1111"
    assert bad_sha == "bbb2222"


def test_run_git_bisect_identifies_culprit_and_resets(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(cmd)
        if cmd[:3] == ["git", "bisect", "start"]:
            return _proc(0, stdout="Bisecting: 2 revisions left to test\n")
        if cmd[:3] == ["git", "bisect", "run"]:
            return _proc(
                0,
                stdout=(
                    "deadbeef1234567890abcdef1234567890abcdef is the first bad commit\n"
                    "commit deadbeef1234567890abcdef1234567890abcdef\n"
                    "Author: SRE Bot <sre@example.com>\n"
                    "    break gate_runner\n"
                ),
            )
        if cmd[:2] == ["git", "show"]:
            return _proc(
                0,
                stdout="deadbeef1234567890abcdef1234567890abcdef|SRE Bot|break gate_runner\nproduction/gate_runner.py\n",
            )
        if cmd[:3] == ["git", "bisect", "reset"]:
            return _proc(0, stdout="Previous HEAD position was ...\n")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    report = run_git_bisect(
        good_sha="aaa1111",
        bad_sha="bbb2222",
        test_cmd="pytest production/gate_runner_test.py --disable-socket",
        repo_root=tmp_path,
        cmd_runner=fake_runner,
    )
    assert isinstance(report, CulpritReport)
    assert report.exit_code == 0
    assert report.culprit_sha == "deadbeef1234567890abcdef1234567890abcdef"
    assert report.culprit_author == "SRE Bot"
    assert report.culprit_subject == "break gate_runner"
    assert "production/gate_runner.py" in report.changed_files
    assert any(c[:3] == ["git", "bisect", "reset"] for c in calls)


def test_find_culprit_end_to_end_with_sponge_and_cli_json(tmp_path: Path, capsys: object) -> None:
    db_path = tmp_path / ".agents" / "telemetry" / "sponge.duckdb"
    init_sponge_db(db_path=db_path)
    record_test_result(
        test_name="tests/sample_test.py",
        status="PASSED",
        duration_ms=10.0,
        exit_code=0,
        git_commit_sha="good111",
        db_path=db_path,
    )
    record_test_result(
        test_name="tests/sample_test.py",
        status="FAILED",
        duration_ms=15.0,
        exit_code=1,
        git_commit_sha="bad222",
        db_path=db_path,
    )

    def fake_runner(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if cmd[:3] == ["git", "bisect", "start"]:
            return _proc(0)
        if cmd[:3] == ["git", "bisect", "run"]:
            return _proc(0, stdout="cafebabe1234 is the first bad commit\n")
        if cmd[:2] == ["git", "show"]:
            return _proc(0, stdout="cafebabe1234|Dev|bad commit\nproduction/foo.py\n")
        if cmd[:3] == ["git", "bisect", "reset"]:
            return _proc(0)
        return _proc(1, stderr="unknown cmd")

    report = find_culprit(
        test_name="tests/sample_test.py",
        test_cmd="pytest tests/sample_test.py --disable-socket",
        db_path=db_path,
        repo_root=tmp_path,
        cmd_runner=fake_runner,
    )
    assert report.exit_code == 0
    assert report.good_sha == "good111"
    assert report.bad_sha == "bad222"
    assert report.culprit_sha == "cafebabe1234"

    rc = main(
        [
            "--test-name",
            "tests/sample_test.py",
            "--db-path",
            str(db_path),
            "--repo-root",
            str(tmp_path),
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["good_sha"] == "good111"
    assert parsed["bad_sha"] == "bad222"


def test_find_culprit_missing_commits_returns_exit_2(tmp_path: Path) -> None:
    db_path = tmp_path / ".agents" / "telemetry" / "sponge.duckdb"
    init_sponge_db(db_path=db_path)
    report = find_culprit(
        test_name="tests/nonexistent_test.py",
        db_path=db_path,
        repo_root=tmp_path,
    )
    assert report.exit_code == 2
