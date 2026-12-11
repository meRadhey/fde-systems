#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for production/error_budget.py: Error Budget & Multi-Window Burn-Rate Alerting."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import sys
import unittest
from unittest.mock import patch

from production.error_budget import (
    ErrorBudgetReport,
    WindowTelemetry,
    calculate_burn_rate,
    evaluate_error_budget,
    load_telemetry_json,
    main,
    parse_utc_timestamp,
    parse_windows_dict,
    within_budget,
)
from production.headless_healer import execute_closed_loop_heal, heal_monorepo


class TestErrorBudgetMathAndParsing(unittest.TestCase):
    def test_calculate_burn_rate(self) -> None:
        # SLO 99.9% -> Error Budget 0.001
        # If bad ratio is 0.0144 (1.44%), burn rate = 0.0144 / 0.001 = 14.4
        self.assertAlmostEqual(calculate_burn_rate(0.0144, 0.001), 14.4, places=4)
        # If bad ratio is 0.006 (0.6%), burn rate = 0.006 / 0.001 = 6.0
        self.assertAlmostEqual(calculate_burn_rate(0.006, 0.001), 6.0, places=4)

    def test_out_of_bounds_slo_raises(self) -> None:
        with self.assertRaises(ValueError):
            evaluate_error_budget("vqlake", 0.0, {}, 100, 0, datetime.now(timezone.utc))
        with self.assertRaises(ValueError):
            evaluate_error_budget("vqlake", 1.0, {}, 100, 0, datetime.now(timezone.utc))
        with self.assertRaises(ValueError):
            evaluate_error_budget("vqlake", 1.5, {}, 100, 0, datetime.now(timezone.utc))
        with self.assertRaises(ValueError):
            evaluate_error_budget("vqlake", -0.05, {}, 100, 0, datetime.now(timezone.utc))

    def test_window_telemetry_invariants(self) -> None:
        with self.assertRaises(ValueError):
            WindowTelemetry(total_events=10, bad_events=15)
        with self.assertRaises(ValueError):
            WindowTelemetry(total_events=-5, bad_events=0)


class TestErrorBudgetEvaluationEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.now_utc = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)

    def test_healthy_service_permitted(self) -> None:
        # SLO 99.9%, very low errors
        windows = {
            "5m": WindowTelemetry(total_events=1000, bad_events=0),
            "30m": WindowTelemetry(total_events=6000, bad_events=1),
            "1h": WindowTelemetry(total_events=12000, bad_events=2),
            "6h": WindowTelemetry(total_events=72000, bad_events=5),
        }
        report = evaluate_error_budget(
            service="vqlake",
            slo_target=0.999,
            windows=windows,
            cumulative_total_events=1_000_000,
            cumulative_bad_events=100,
            now_utc=self.now_utc,
        )
        self.assertTrue(report.passed)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.decision, "RELEASE_PERMITTED")
        self.assertFalse(report.tier_1_triggered)
        self.assertFalse(report.tier_2_triggered)
        self.assertFalse(report.period_exhausted)
        self.assertGreater(report.remaining_budget_pct, 80.0)

    def test_tier_1_burn_rate_blocked(self) -> None:
        # Tier 1 trigger: 1h >= 14.4 AND 5m >= 14.4
        # For SLO 99.9% (E=0.001), 14.4x requires bad_ratio >= 0.0144
        windows = {
            "5m": WindowTelemetry(total_events=1000, bad_events=15),   # 15/1000 = 0.015 -> 15.0x
            "1h": WindowTelemetry(total_events=10000, bad_events=150), # 150/10000 = 0.015 -> 15.0x
        }
        report = evaluate_error_budget(
            service="botmart",
            slo_target=0.999,
            windows=windows,
            cumulative_total_events=100_000,
            cumulative_bad_events=50,
            now_utc=self.now_utc,
        )
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "RELEASE_BLOCKED_TIER1_BURN_RATE")
        self.assertTrue(report.tier_1_triggered)

    def test_tier_2_burn_rate_blocked(self) -> None:
        # Tier 2 trigger: 6h >= 6.0 AND 30m >= 6.0
        # For SLO 99.9% (E=0.001), 6.0x requires bad_ratio >= 0.006
        windows = {
            "30m": WindowTelemetry(total_events=5000, bad_events=35), # 35/5000 = 0.007 -> 7.0x
            "6h": WindowTelemetry(total_events=60000, bad_events=420), # 420/60000 = 0.007 -> 7.0x
        }
        report = evaluate_error_budget(
            service="portfolio",
            slo_target=0.999,
            windows=windows,
            cumulative_total_events=200_000,
            cumulative_bad_events=100,
            now_utc=self.now_utc,
        )
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "RELEASE_BLOCKED_TIER2_BURN_RATE")
        self.assertTrue(report.tier_2_triggered)

    def test_period_budget_exhaustion_blocked(self) -> None:
        # 1M total events with 0.999 SLO allows 1000 bad events
        # If cumulative bad = 1050, budget is exhausted
        windows = {
            "5m": WindowTelemetry(total_events=1000, bad_events=0),
            "1h": WindowTelemetry(total_events=12000, bad_events=0),
        }
        report = evaluate_error_budget(
            service="idfc_dispute",
            slo_target=0.999,
            windows=windows,
            cumulative_total_events=1_000_000,
            cumulative_bad_events=1050,
            now_utc=self.now_utc,
        )
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "RELEASE_BLOCKED_BUDGET_EXHAUSTED")
        self.assertTrue(report.period_exhausted)
        self.assertEqual(report.remaining_budget_pct, 0.0)

    def test_emergency_p0_incident_override_permitted(self) -> None:
        # Exhausted budget normally blocks, but emergency override passes
        windows = {
            "5m": WindowTelemetry(total_events=1000, bad_events=20),
            "1h": WindowTelemetry(total_events=10000, bad_events=200),
        }
        report = evaluate_error_budget(
            service="vqlake",
            slo_target=0.999,
            windows=windows,
            cumulative_total_events=1_000_000,
            cumulative_bad_events=2000,
            now_utc=self.now_utc,
            emergency_p0_incident="INC-88912-OUTAGE-FIX",
        )
        self.assertTrue(report.passed)
        self.assertEqual(report.exit_code, 0)
        self.assertIn("RELEASE_PERMITTED_EMERGENCY_OVERRIDE", report.decision)
        self.assertEqual(report.emergency_override, "INC-88912-OUTAGE-FIX")

    def test_ai_llm_slo_metrics_breach(self) -> None:
        # AI inference latency / token ceiling violations
        ai_metrics = {
            "total_inferences": 10000,
            "latency_slo_violations": 150,  # 150/10000 = 0.015 -> 15.0x burn rate
            "token_ceiling_violations": 10,
        }
        report = evaluate_error_budget(
            service="gemini_agent",
            slo_target=0.999,
            windows={},
            cumulative_total_events=100_000,
            cumulative_bad_events=10,
            now_utc=self.now_utc,
            ai_llm_metrics=ai_metrics,
        )
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertTrue(report.tier_1_triggered)


class TestCLIContract(unittest.TestCase):
    def test_cli_healthy_exit_0(self) -> None:
        telemetry = json.dumps({
            "service": "vqlake",
            "slo_target": 0.999,
            "cumulative_total_events": 100000,
            "cumulative_bad_events": 10,
            "windows": {
                "5m": {"total_events": 500, "bad_events": 0},
                "1h": {"total_events": 6000, "bad_events": 1},
            },
        })
        code = main([
            "--telemetry", telemetry,
            "--now", "2026-11-27T12:00:00Z",
        ])
        self.assertEqual(code, 0)

    def test_cli_healthy_json_exit_0(self) -> None:
        telemetry = json.dumps({
            "service": "vqlake",
            "slo_target": 0.999,
            "cumulative_total_events": 100000,
            "cumulative_bad_events": 10,
            "windows": {},
        })
        stdout_capture = io.StringIO()
        with patch("sys.stdout", stdout_capture):
            code = main([
                "--telemetry", telemetry,
                "--now", "2026-11-27T12:00:00Z",
                "--json",
            ])
        self.assertEqual(code, 0)
        data = json.loads(stdout_capture.getvalue())
        self.assertTrue(data["passed"])
        self.assertEqual(data["decision"], "RELEASE_PERMITTED")

    def test_cli_tier1_breach_exit_1(self) -> None:
        telemetry = json.dumps({
            "service": "vqlake",
            "slo_target": 0.999,
            "cumulative_total_events": 100000,
            "cumulative_bad_events": 10,
            "windows": {
                "5m": {"total_events": 1000, "bad_events": 15},
                "1h": {"total_events": 10000, "bad_events": 150},
            },
        })
        code = main([
            "--telemetry", telemetry,
            "--now", "2026-11-27T12:00:00Z",
        ])
        self.assertEqual(code, 1)

    def test_cli_emergency_override_exit_0(self) -> None:
        telemetry = json.dumps({
            "service": "vqlake",
            "slo_target": 0.999,
            "cumulative_total_events": 100000,
            "cumulative_bad_events": 5000, # exhausted
            "windows": {},
        })
        code = main([
            "--telemetry", telemetry,
            "--now", "2026-11-27T12:00:00Z",
            "--emergency-p0-incident", "INC-5510-CRITICAL",
        ])
        self.assertEqual(code, 0)

    def test_cli_out_of_bounds_slo_exit_2(self) -> None:
        telemetry = json.dumps({
            "service": "vqlake",
            "slo_target": 1.5,
        })
        code = main([
            "--telemetry", telemetry,
            "--now", "2026-11-27T12:00:00Z",
        ])
        self.assertEqual(code, 2)

    def test_cli_missing_args_exit_2(self) -> None:
        code = main([])
        self.assertEqual(code, 2)


class TestWithinBudgetAndHealerFreeze(unittest.TestCase):
    def test_within_budget_valid_and_boundary(self) -> None:
        self.assertTrue(within_budget(0.0, 0.0))
        self.assertTrue(within_budget(0.0, 10.0))
        self.assertTrue(within_budget(2.5, 10.0))
        self.assertTrue(within_budget(10.0, 10.0))

    def test_within_budget_over_budget_and_negative_cases(self) -> None:
        self.assertFalse(within_budget(10.01, 10.0))
        self.assertFalse(within_budget(-0.01, 10.0))
        self.assertFalse(within_budget(0.0, -1.0))
        self.assertFalse(within_budget(float("nan"), 10.0))
        self.assertFalse(within_budget(1.0, float("nan")))

    def test_execute_closed_loop_heal_freeze_over_budget(self) -> None:
        called = []

        def fail_if_called(*args, **kwargs):
            called.append(True)
            raise AssertionError("Should not run when FREEZE_OVER_BUDGET")

        receipt = execute_closed_loop_heal(
            intent="fix botmart sniper",
            root_cause="Costly repair exceeds fix value",
            service="botmart",
            estimated_cost_usd=15.0,
            fix_value_usd=5.0,
            monarchy_runner=fail_if_called,
            slack_transport=fail_if_called,
        )
        self.assertFalse(receipt.success)
        self.assertEqual(receipt.exit_code, 1)
        self.assertEqual(receipt.status, "FREEZE_OVER_BUDGET")
        self.assertIn("FREEZE_OVER_BUDGET", receipt.error or "")
        self.assertFalse(receipt.reply_posted)
        self.assertEqual(called, [])

    def test_execute_closed_loop_heal_negative_cost_freezes(self) -> None:
        receipt = execute_closed_loop_heal(
            intent="fix botmart sniper",
            root_cause="Invalid negative cost estimate",
            service="botmart",
            estimated_cost_usd=-1.0,
            fix_value_usd=5.0,
        )
        self.assertFalse(receipt.success)
        self.assertEqual(receipt.exit_code, 1)
        self.assertEqual(receipt.status, "FREEZE_OVER_BUDGET")

    def test_heal_monorepo_freeze_over_budget(self) -> None:
        with (
            patch(
                "production.headless_healer.run_cmd",
                side_effect=AssertionError("Should not run when FREEZE_OVER_BUDGET"),
            ),
            patch(
                "production.headless_healer.run_live_probes",
                side_effect=AssertionError("Should not run when FREEZE_OVER_BUDGET"),
            ),
        ):
            receipt = heal_monorepo(
                estimated_cost_usd=15.0,
                fix_value_usd=5.0,
            )
            self.assertFalse(receipt.success)
            self.assertEqual(receipt.exit_code, 1)
            self.assertEqual(receipt.steps_executed, 0)
            self.assertEqual(receipt.actions, [])
            self.assertIn("FREEZE_OVER_BUDGET", receipt.reason)

            with patch("production.error_budget.within_budget", return_value=False):
                default_receipt = heal_monorepo()
            self.assertFalse(default_receipt.success)
            self.assertEqual(default_receipt.exit_code, 1)
            self.assertIn("FREEZE_OVER_BUDGET", default_receipt.reason)


if __name__ == "__main__":
    unittest.main()
