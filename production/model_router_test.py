#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit and boundary tests for production.model_router.

Tests:
1. Exit 0: Healthy model routing (permitted as requested, or gracefully degraded).
2. Exit 1: Policy/budget/latency/overload/SLO breach triggering BLOCK_AND_RESET.
3. Exit 2: Missing/corrupt policy, corrupt JSONL, unknown model ID, invalid now_utc.
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile
import unittest

from production.model_router import (
    RoutingPolicy,
    evaluate_model_route,
    load_policy,
    main,
    parse_utc_timestamp,
)


class ModelRouterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.now_utc = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
        self.policy_dict = {
            "schema_version": "1.0.0",
            "task_to_tier": {
                "RECON": "flash_lite",
                "LINT_TEST": "flash_lite",
                "SERVICE_IMPL": "flash",
                "HIGH_RISK_DESIGN": "pro",
            },
            "tier_to_default_model": {
                "flash_lite": "gemini-3.5-flash-lite",
                "flash": "gemini-3.8-flash",
                "pro": "gemini-3.1-pro",
            },
            "slo_and_latency_ceilings": {
                "max_p95_latency_ms": 5000.0,
                "max_burn_rate": 6.0,
                "min_budget_remaining_ratio_for_pro": 0.15,
            },
            "overload_shedding_caps": {
                "max_client_rejection_probability": 0.50,
                "block_and_reset_rejection_probability": 0.80,
                "max_server_cpu_pct": 85.0,
            },
            "safe_bounds": {
                "budget_ratio_min": 0.0,
                "budget_ratio_max": 1.0,
                "latency_ms_min": 0.0,
                "latency_ms_max": 60000.0,
                "burn_rate_min": 0.0,
                "burn_rate_max": 100.0,
            },
        }
        self.policy = RoutingPolicy.from_dict(self.policy_dict)

    def test_exit_0_healthy_route_permitted(self) -> None:
        """Exit 0: Healthy request within limits is permitted."""
        report = evaluate_model_route(
            requested_model="gemini-3.8-flash",
            task_category="SERVICE_IMPL",
            now_utc=self.now_utc,
            policy=self.policy,
            observed_p95_latency_ms=120.0,
            burn_rate=0.5,
            client_rejection_probability=0.0,
        )
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.decision, "PERMITTED")
        self.assertEqual(report.effective_model, "gemini-3.8-flash")
        self.assertEqual(report.effective_tier, "flash")

    def test_exit_0_downgrade_pro_on_low_budget_ratio(self) -> None:
        """Exit 0: Pro requested with low budget ratio (< 0.15) gracefully downgrades to flash."""
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            ledger_path = Path(f.name)

        try:
            from production.session_cost import record_turn_usage

            record_turn_usage(
                ledger_path=ledger_path,
                model="pro",
                uncached_input_tokens=100_000,
                cached_input_tokens=0,
                output_tokens=150_000,
                thinking_tokens=0,
            )

            report = evaluate_model_route(
                requested_model="gemini-3.1-pro",
                task_category="HIGH_RISK_DESIGN",
                now_utc=self.now_utc,
                policy=self.policy,
                ledger_path=ledger_path,
                max_budget_usd=Decimal("1.00"),
            )
            self.assertEqual(report.exit_code, 0)
            self.assertEqual(report.decision, "DOWNGRADED")
            self.assertEqual(report.effective_tier, "flash")
            self.assertEqual(report.effective_model, "gemini-3.8-flash")
            self.assertTrue(any("downgraded 'pro' -> 'flash'" in r for r in report.reasons))
        finally:
            if ledger_path.exists():
                ledger_path.unlink()

    def test_exit_0_downgrade_on_high_latency(self) -> None:
        """Exit 0: Observed latency > ceiling degrades model tier."""
        report = evaluate_model_route(
            requested_model="gemini-3.8-flash",
            task_category="SERVICE_IMPL",
            now_utc=self.now_utc,
            policy=self.policy,
            observed_p95_latency_ms=6500.0,  # > 5000.0
        )
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.decision, "DOWNGRADED")
        self.assertEqual(report.effective_tier, "flash_lite")

    def test_exit_1_block_and_reset_on_budget_exhaustion(self) -> None:
        """Exit 1: Budget fully exhausted triggers BLOCK_AND_RESET."""
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            ledger_path = Path(f.name)

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as sf:
            session_path = Path(sf.name)

        try:
            from production.session_cost import record_turn_usage

            # Budget cap $1.00, record usage that exceeds it ($1.25)
            record_turn_usage(
                ledger_path=ledger_path,
                model="pro",
                uncached_input_tokens=1_000_000,
                cached_input_tokens=0,
                output_tokens=0,
                thinking_tokens=0,
            )

            report = evaluate_model_route(
                requested_model="gemini-3.8-flash",
                task_category="SERVICE_IMPL",
                now_utc=self.now_utc,
                policy=self.policy,
                ledger_path=ledger_path,
                max_budget_usd=Decimal("1.00"),
                active_session_path=session_path,
                apply_reset=True,
            )
            self.assertEqual(report.exit_code, 1)
            self.assertEqual(report.decision, "BLOCK_AND_RESET")
            self.assertTrue(report.applied_reset)

            with open(session_path, "r") as pf:
                session_data = json.load(pf)
            self.assertEqual(session_data["session_state"], "BLOCKED_AND_RESET")
            self.assertEqual(session_data["effective_tier"], "flash_lite")
        finally:
            if ledger_path.exists():
                ledger_path.unlink()
            if session_path.exists():
                session_path.unlink()

    def test_exit_1_block_and_reset_on_deadline_expired(self) -> None:
        """Exit 1: Deadline expired triggers BLOCK_AND_RESET."""
        deadline = self.now_utc - timedelta(seconds=1)
        report = evaluate_model_route(
            requested_model="gemini-3.8-flash",
            task_category="SERVICE_IMPL",
            now_utc=self.now_utc,
            policy=self.policy,
            deadline_utc=deadline,
        )
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "BLOCK_AND_RESET")
        self.assertTrue(report.deadline_expired)

    def test_exit_1_block_and_reset_on_extreme_overload(self) -> None:
        """Exit 1: Extreme rejection probability triggers BLOCK_AND_RESET."""
        report = evaluate_model_route(
            requested_model="gemini-3.8-flash",
            task_category="SERVICE_IMPL",
            now_utc=self.now_utc,
            policy=self.policy,
            client_rejection_probability=0.85,  # >= 0.80
        )
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "BLOCK_AND_RESET")

    def test_exit_2_unknown_model_fail_closed(self) -> None:
        """Exit 2: Unknown model identifier fails closed."""
        with self.assertRaises(ValueError):
            evaluate_model_route(
                requested_model="unsupported-model-xyz",
                task_category="SERVICE_IMPL",
                now_utc=self.now_utc,
                policy=self.policy,
            )

    def test_exit_2_naive_now_utc_fail_closed(self) -> None:
        """Exit 2: Naive datetime without UTC timezone fails closed."""
        naive_dt = datetime(2026, 11, 28, 12, 0, 0)
        with self.assertRaises(ValueError):
            evaluate_model_route(
                requested_model="gemini-3.8-flash",
                task_category="SERVICE_IMPL",
                now_utc=naive_dt,
                policy=self.policy,
            )

    def test_cli_execution_exit_codes(self) -> None:
        """CLI runs verify verbatim Exit 0, Exit 1, and Exit 2."""
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(self.policy_dict, f)
            policy_file = f.name

        try:
            # CLI Exit 0
            code_0 = main([
                "--requested-model", "gemini-3.8-flash",
                "--policy", policy_file,
                "--now", "2026-11-28T12:00:00+00:00",
                "--p95-latency-ms", "50.0",
                "--json",
            ])
            self.assertEqual(code_0, 0)

            # CLI Exit 1 (BLOCK_AND_RESET on deadline)
            code_1 = main([
                "--requested-model", "gemini-3.8-flash",
                "--policy", policy_file,
                "--now", "2026-11-28T12:00:00+00:00",
                "--deadline", "2026-11-28T11:59:59+00:00",
                "--json",
            ])
            self.assertEqual(code_1, 1)

            # CLI Exit 2 (invalid now timestamp)
            code_2 = main([
                "--requested-model", "gemini-3.8-flash",
                "--policy", policy_file,
                "--now", "invalid-timestamp",
            ])
            self.assertEqual(code_2, 2)
        finally:
            if os.path.exists(policy_file):
                os.unlink(policy_file)


if __name__ == "__main__":
    unittest.main()
