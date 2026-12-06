#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for services/vqlake/circuit_breaker.py."""

from __future__ import annotations

import unittest
from services.vqlake.circuit_breaker import (
    CircuitOpenError,
    OutboundCircuitBreaker,
)


class TestOutboundCircuitBreaker(unittest.TestCase):

    def test_closed_circuit_executes_successfully(self) -> None:
        cb = OutboundCircuitBreaker("test_service", failure_threshold=2, cooldown_seconds=0.1)
        self.assertEqual(cb.state, "CLOSED")

        result = cb.execute(lambda x, y: x + y, 2, 3)
        self.assertEqual(result, 5)
        self.assertEqual(cb.state, "CLOSED")

    def test_circuit_trips_to_open_after_consecutive_failures(self) -> None:
        cb = OutboundCircuitBreaker("test_fail", failure_threshold=2, cooldown_seconds=10.0)

        def failing_call():
            raise ConnectionError("Network down")

        # 1st failure
        with self.assertRaises(ConnectionError):
            cb.execute(failing_call)
        self.assertEqual(cb.state, "CLOSED")

        # 2nd failure -> Trips OPEN
        with self.assertRaises(ConnectionError):
            cb.execute(failing_call)
        self.assertEqual(cb.state, "OPEN")

        # Subsequent call fast-fails without executing target function
        with self.assertRaises(CircuitOpenError) as ctx:
            cb.execute(failing_call)
        self.assertIn("fast-failing", str(ctx.exception).lower())

    def test_circuit_half_open_recovery(self) -> None:
        import time
        cb = OutboundCircuitBreaker("test_recovery", failure_threshold=1, cooldown_seconds=0.05)

        with self.assertRaises(ValueError):
            cb.execute(lambda: (_ for _ in ()).throw(ValueError("boom")))
        self.assertEqual(cb.state, "OPEN")

        # Wait for cooldown
        time.sleep(0.06)
        self.assertEqual(cb.state, "HALF_OPEN")

        # Successful trial recovers to CLOSED
        res = cb.execute(lambda: "recovered")
        self.assertEqual(res, "recovered")
        self.assertEqual(cb.state, "CLOSED")

    def test_execute_with_fallback_when_open_and_on_failure(self) -> None:
        cb = OutboundCircuitBreaker("test_fallback", failure_threshold=2, cooldown_seconds=10.0)
        calls = {"primary": 0, "fallback": 0}

        def failing_call():
            calls["primary"] += 1
            raise ConnectionError("endpoint unreachable")

        def fallback_fn():
            calls["fallback"] += 1
            return "degraded_ok"

        # 1st failure -> falls back instead of crashing
        res1 = cb.execute_with_fallback(failing_call, fallback_fn)
        self.assertEqual(res1, "degraded_ok")
        self.assertEqual(cb.state, "CLOSED")

        # 2nd failure -> trips OPEN and falls back
        res2 = cb.execute_with_fallback(failing_call, fallback_fn)
        self.assertEqual(res2, "degraded_ok")
        self.assertEqual(cb.state, "OPEN")
        self.assertEqual(calls["primary"], 2)

        # 3rd call while OPEN -> fast-fails directly to fallback WITHOUT invoking primary
        res3 = cb.execute_with_fallback(failing_call, fallback_fn)
        self.assertEqual(res3, "degraded_ok")
        self.assertEqual(calls["primary"], 2)
        self.assertEqual(calls["fallback"], 3)

        stats = cb.stats()
        self.assertEqual(stats["state"], "OPEN")
        self.assertGreaterEqual(stats["rejected_count"], 1)
        self.assertEqual(stats["fallback_count"], 3)

        cb.reset()
        self.assertEqual(cb.state, "CLOSED")
        self.assertEqual(cb.execute_with_fallback(lambda: "live_ok", fallback_fn), "live_ok")

    def test_execute_with_fallback_open_only_reraises_when_closed(self) -> None:
        cb = OutboundCircuitBreaker("test_open_only", failure_threshold=1, cooldown_seconds=10.0)
        with self.assertRaises(RuntimeError):
            cb.execute_with_fallback(
                lambda: (_ for _ in ()).throw(RuntimeError("boom")),
                "cached_fallback",
                fallback_on_failure=False,
            )
        self.assertEqual(cb.state, "OPEN")
        # While OPEN, returns static fallback without invoking func
        res = cb.execute_with_fallback(
            lambda: (_ for _ in ()).throw(AssertionError("should not run")),
            "cached_fallback",
            fallback_on_failure=False,
        )
        self.assertEqual(res, "cached_fallback")


if __name__ == "__main__":
    unittest.main()
