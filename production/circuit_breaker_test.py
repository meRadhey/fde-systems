#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for Google SRE Circuit Breaker & Retry Budget Invariant."""

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import unittest

from production.circuit_breaker import (
    CircuitBreakerConfig,
    CircuitBreakerSnapshot,
    CircuitState,
    evaluate_circuit_breaker,
    load_state_json,
    parse_utc_timestamp,
)

PYTHON = sys.executable
REPO_ROOT = Path(__file__).resolve().parent.parent


class CircuitBreakerTest(unittest.TestCase):
    """Verifies 3-state circuit breaker and Google SRE retry budget invariant."""

    def test_closed_state_transitions(self):
        """Circuit stays CLOSED under healthy traffic and trips OPEN upon failure threshold."""
        now = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)

        # 10 requests, 2 failures -> 20% < 50% -> Stays CLOSED
        healthy_snap = CircuitBreakerSnapshot(
            service="vqlake",
            state=CircuitState.CLOSED,
            request_history=["SUCCESS"] * 8 + ["FAILURE"] * 2,
        )
        res_h = evaluate_circuit_breaker(healthy_snap, now)
        self.assertEqual(res_h.current_state, CircuitState.CLOSED)
        self.assertTrue(res_h.passed)
        self.assertEqual(res_h.exit_code, 0)

        # 10 requests, 6 failures -> 60% >= 50% -> Trips OPEN
        failing_snap = CircuitBreakerSnapshot(
            service="vqlake",
            state=CircuitState.CLOSED,
            request_history=["SUCCESS"] * 4 + ["FAILURE"] * 6,
        )
        res_f = evaluate_circuit_breaker(failing_snap, now)
        self.assertEqual(res_f.current_state, CircuitState.OPEN)
        self.assertFalse(res_f.passed)
        self.assertEqual(res_f.exit_code, 1)

    def test_open_cooldown_and_half_open_transitions(self):
        """Circuit remains OPEN during cooldown, transitions to HALF_OPEN after cooldown."""
        tripped_at = "2026-11-27T12:00:00Z"

        # 15 seconds later (< 30s cooldown) -> Remains OPEN
        now_15s = datetime(2026, 11, 27, 12, 0, 15, tzinfo=timezone.utc)
        snap_open = CircuitBreakerSnapshot(
            service="vqlake",
            state=CircuitState.OPEN,
            tripped_at_utc=tripped_at,
        )
        res_cooldown = evaluate_circuit_breaker(snap_open, now_15s)
        self.assertEqual(res_cooldown.current_state, CircuitState.OPEN)
        self.assertFalse(res_cooldown.passed)

        # 31 seconds later (>= 30s cooldown) -> Transitions to HALF_OPEN
        now_31s = datetime(2026, 11, 27, 12, 0, 31, tzinfo=timezone.utc)
        res_half = evaluate_circuit_breaker(snap_open, now_31s)
        self.assertEqual(res_half.current_state, CircuitState.HALF_OPEN)

        # HALF_OPEN with 3 trial successes -> Recovers to CLOSED
        snap_recovering = CircuitBreakerSnapshot(
            service="vqlake",
            state=CircuitState.HALF_OPEN,
            trial_successes=3,
            trial_failures=0,
        )
        res_recovered = evaluate_circuit_breaker(snap_recovering, now_31s)
        self.assertEqual(res_recovered.current_state, CircuitState.CLOSED)
        self.assertTrue(res_recovered.passed)
        self.assertEqual(res_recovered.exit_code, 0)

        # HALF_OPEN with trial failure -> Reverts to OPEN
        snap_probe_failed = CircuitBreakerSnapshot(
            service="vqlake",
            state=CircuitState.HALF_OPEN,
            trial_successes=1,
            trial_failures=1,
        )
        res_probe_failed = evaluate_circuit_breaker(snap_probe_failed, now_31s)
        self.assertEqual(res_probe_failed.current_state, CircuitState.OPEN)
        self.assertFalse(res_probe_failed.passed)
        self.assertEqual(res_probe_failed.exit_code, 1)

    def test_google_retry_budget_invariant(self):
        """Retry ratio <= 10% (0.10) invariant prevents retry storms."""
        now = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)

        # Compliant: 100 requests, 10 retries = 0.10 <= 0.10 cap
        compliant_snap = CircuitBreakerSnapshot(
            service="vqlake",
            state=CircuitState.CLOSED,
            request_history=["SUCCESS"] * 10,
            original_requests_count=100,
            retry_attempts_count=10,
        )
        res_c = evaluate_circuit_breaker(compliant_snap, now)
        self.assertFalse(res_c.retry_budget_breached)
        self.assertTrue(res_c.passed)
        self.assertEqual(res_c.exit_code, 0)

        # Breach: 100 requests, 15 retries = 0.15 > 0.10 cap -> Retry storm detected!
        storm_snap = CircuitBreakerSnapshot(
            service="vqlake",
            state=CircuitState.CLOSED,
            request_history=["SUCCESS"] * 10,
            original_requests_count=100,
            retry_attempts_count=15,
        )
        res_s = evaluate_circuit_breaker(storm_snap, now)
        self.assertTrue(res_s.retry_budget_breached)
        self.assertFalse(res_s.passed)
        self.assertEqual(res_s.exit_code, 1)
        self.assertEqual(res_s.decision, "RETRY_BUDGET_BREACHED")

    def test_cli_contract_exit_codes(self):
        """CLI: Exit 0 (CLOSED & retry cap ok), Exit 1 (OPEN or retry storm), Exit 2 (bad input)."""
        now_str = "2026-11-27T12:00:00Z"

        # Exit 0
        state_closed = {
            "service": "vqlake",
            "state": "CLOSED",
            "request_history": ["SUCCESS", "SUCCESS", "SUCCESS", "SUCCESS", "SUCCESS"],
            "original_requests_count": 100,
            "retry_attempts_count": 5,
        }
        res_0 = subprocess.run(
            [PYTHON, "-m", "production.circuit_breaker", "--state", json.dumps(state_closed), "--now", now_str, "--json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_0.returncode, 0, f"Expected Exit 0, got {res_0.returncode}")
        data_0 = json.loads(res_0.stdout)
        self.assertTrue(data_0["passed"])
        self.assertEqual(data_0["current_state"], "CLOSED")

        # Exit 1: OPEN state
        state_open = {
            "service": "vqlake",
            "state": "OPEN",
            "tripped_at_utc": "2026-11-27T11:59:50Z",
        }
        res_1 = subprocess.run(
            [PYTHON, "-m", "production.circuit_breaker", "--state", json.dumps(state_open), "--now", now_str, "--json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_1.returncode, 1, f"Expected Exit 1, got {res_1.returncode}")
        data_1 = json.loads(res_1.stdout)
        self.assertFalse(data_1["passed"])
        self.assertEqual(data_1["current_state"], "OPEN")

        # Exit 2: Invalid JSON
        res_2 = subprocess.run(
            [PYTHON, "-m", "production.circuit_breaker", "--state", "{invalid_json", "--now", now_str],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_2.returncode, 2, f"Expected Exit 2, got {res_2.returncode}")


if __name__ == "__main__":
    unittest.main()
