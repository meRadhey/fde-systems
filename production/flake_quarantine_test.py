#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for production/flake_quarantine.py: Google Sponge Flaky Test Quarantine."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from production.flake_quarantine import (
    QuarantineManifestEntry,
    TestRunRecord,
    auto_quarantine_flaky_tests,
    calculate_adjacent_flip_rate,
    evaluate_test_flakiness,
    load_history_json,
    load_manifest_json,
    main,
    parse_utc_timestamp,
)


class TestFlakeQuarantineMathAndParsing(unittest.TestCase):
    def test_calculate_adjacent_flip_rate(self) -> None:
        self.assertEqual(calculate_adjacent_flip_rate([]), 0.0)
        self.assertEqual(calculate_adjacent_flip_rate(["PASS"]), 0.0)
        self.assertEqual(calculate_adjacent_flip_rate(["PASS", "PASS", "PASS"]), 0.0)
        self.assertEqual(calculate_adjacent_flip_rate(["FAIL", "FAIL", "FAIL"]), 0.0)

        # PASS -> FAIL -> PASS -> FAIL (3 flips in 3 transitions)
        self.assertEqual(calculate_adjacent_flip_rate(["PASS", "FAIL", "PASS", "FAIL"]), 1.0)

        # PASS -> PASS -> PASS -> FAIL (1 flip in 3 transitions = 1/3 = 0.333...)
        self.assertAlmostEqual(
            calculate_adjacent_flip_rate(["PASS", "PASS", "PASS", "FAIL"]),
            1.0 / 3.0,
            places=4,
        )

    def test_parse_utc_timestamp(self) -> None:
        dt1 = parse_utc_timestamp("2026-11-27T12:00:00Z")
        self.assertEqual(dt1.tzinfo, timezone.utc)
        self.assertEqual(dt1.year, 2026)

        dt2 = parse_utc_timestamp("2026-11-27T12:00:00+00:00")
        self.assertEqual(dt1, dt2)

        with self.assertRaises(ValueError):
            parse_utc_timestamp("invalid-date")


class TestFlakinessEvaluationEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.now_utc = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)

    def test_all_healthy_pass(self) -> None:
        history = [
            TestRunRecord("test_alpha", "PASS", self.now_utc - timedelta(hours=i))
            for i in range(10)
        ]
        report = evaluate_test_flakiness(history, {}, self.now_utc)
        self.assertTrue(report.passed)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.healthy_count, 1)
        self.assertEqual(report.flaky_active_count, 0)
        self.assertEqual(report.test_evaluations["test_alpha"]["classification"], "HEALTHY_PASS")

    def test_deterministic_fail_blocked(self) -> None:
        history = [
            TestRunRecord("test_broken", "FAIL", self.now_utc - timedelta(hours=3 - i))
            for i in range(3)
        ]
        report = evaluate_test_flakiness(history, {}, self.now_utc)
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.deterministic_fail_count, 1)
        self.assertEqual(report.test_evaluations["test_broken"]["classification"], "DETERMINISTIC_FAIL")

    def test_flaky_active_blocked(self) -> None:
        # Alternating PASS and FAIL (flip rate 1.0 >= 0.05)
        history = [
            TestRunRecord("test_flaky", "PASS", self.now_utc - timedelta(hours=4)),
            TestRunRecord("test_flaky", "FAIL", self.now_utc - timedelta(hours=3)),
            TestRunRecord("test_flaky", "PASS", self.now_utc - timedelta(hours=2)),
            TestRunRecord("test_flaky", "FAIL", self.now_utc - timedelta(hours=1)),
        ]
        report = evaluate_test_flakiness(history, {}, self.now_utc)
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.flaky_active_count, 1)
        self.assertEqual(report.test_evaluations["test_flaky"]["classification"], "FLAKY_ACTIVE")

    def test_quarantined_valid_within_7_days(self) -> None:
        # Test is flaky but registered in manifest 3 days ago
        history = [
            TestRunRecord("test_flaky", "PASS", self.now_utc - timedelta(hours=2)),
            TestRunRecord("test_flaky", "FAIL", self.now_utc - timedelta(hours=1)),
        ]
        manifest = {
            "test_flaky": QuarantineManifestEntry(
                test_id="test_flaky",
                quarantined_at_utc=self.now_utc - timedelta(days=3),
            )
        }
        report = evaluate_test_flakiness(history, manifest, self.now_utc)
        self.assertTrue(report.passed)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.quarantined_valid_count, 1)
        self.assertEqual(report.test_evaluations["test_flaky"]["classification"], "QUARANTINED_VALID")

    def test_quarantined_expired_exceeding_7_days_blocked(self) -> None:
        # Registered 8 days ago (exceeding 7-day SLA)
        history = [
            TestRunRecord("test_forgotten", "PASS", self.now_utc - timedelta(hours=2)),
            TestRunRecord("test_forgotten", "FAIL", self.now_utc - timedelta(hours=1)),
        ]
        manifest = {
            "test_forgotten": QuarantineManifestEntry(
                test_id="test_forgotten",
                quarantined_at_utc=self.now_utc - timedelta(days=8),
            )
        }
        report = evaluate_test_flakiness(history, manifest, self.now_utc)
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.quarantine_expired_count, 1)
        self.assertEqual(report.test_evaluations["test_forgotten"]["classification"], "QUARANTINE_EXPIRED")


class TestCLIContractAndAutoQuarantine(unittest.TestCase):
    def test_cli_healthy_exit_0(self) -> None:
        history_json = json.dumps([
            {"test_id": "test_1", "status": "PASS", "timestamp_utc": "2026-11-27T10:00:00Z"},
            {"test_id": "test_1", "status": "PASS", "timestamp_utc": "2026-11-27T11:00:00Z"},
        ])
        manifest_json = json.dumps({"quarantined_tests": {}})
        code = main([
            "--history", history_json,
            "--manifest", manifest_json,
            "--now", "2026-11-27T12:00:00Z",
        ])
        self.assertEqual(code, 0)

    def test_cli_flaky_active_exit_1(self) -> None:
        history_json = json.dumps([
            {"test_id": "test_flake", "status": "PASS", "timestamp_utc": "2026-11-27T10:00:00Z"},
            {"test_id": "test_flake", "status": "FAIL", "timestamp_utc": "2026-11-27T11:00:00Z"},
        ])
        manifest_json = json.dumps({"quarantined_tests": {}})
        code = main([
            "--history", history_json,
            "--manifest", manifest_json,
            "--now", "2026-11-27T12:00:00Z",
        ])
        self.assertEqual(code, 1)

    def test_cli_auto_quarantine_recovers_to_exit_0(self) -> None:
        history_json = json.dumps([
            {"test_id": "test_flake", "status": "PASS", "timestamp_utc": "2026-11-27T10:00:00Z"},
            {"test_id": "test_flake", "status": "FAIL", "timestamp_utc": "2026-11-27T11:00:00Z"},
        ])
        manifest_json = json.dumps({"quarantined_tests": {}})
        code = main([
            "--history", history_json,
            "--manifest", manifest_json,
            "--now", "2026-11-27T12:00:00Z",
            "--auto-quarantine",
        ])
        self.assertEqual(code, 0)

    def test_cli_malformed_json_exit_2(self) -> None:
        code = main([
            "--history", "not-valid-json",
            "--manifest", "{}",
            "--now", "2026-11-27T12:00:00Z",
        ])
        self.assertEqual(code, 2)

    def test_cli_missing_args_exit_2(self) -> None:
        code = main([])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
