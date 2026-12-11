#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for TAP Parallel Hermetic Test Runner."""

from pathlib import Path
from unittest.mock import patch
import pytest

from production.tap_runner import (
    TapReceipt,
    find_buildifier,
    run_tap,
)


def test_find_buildifier():
    path = find_buildifier()
    # On this machine buildifier is installed at /opt/homebrew/bin/buildifier
    assert path is not None
    assert Path(path).exists()


def test_tap_receipt_model():
    receipt = TapReceipt(
        passed=True,
        exit_code=0,
        tests_run=10,
        duration_ms=123.45,
        buildifier_passed=True,
        pytest_passed=True,
        details="All green",
    )
    assert receipt.passed is True
    assert receipt.exit_code == 0
    assert receipt.tests_run == 10


def test_run_tap_mock_failure():
    class MockProcessFail:
        returncode = 1
        stdout = "1 failed, 5 passed"
        stderr = "AssertionError"

    with patch("subprocess.run", return_value=MockProcessFail()):
        receipt = run_tap(num_cores=2, use_cache=False)
        assert receipt.passed is False
        assert receipt.exit_code == 1
        assert receipt.pytest_passed is False
