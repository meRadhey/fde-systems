#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for production/canary_metrics.py: Automated Kayenta Canary Gate."""

from __future__ import annotations

import io
import json
import sys
import unittest
from unittest.mock import patch

from production.canary_metrics import (
    CanaryVerdictReport,
    MetricEvaluation,
    evaluate_canary,
    evaluate_metric,
    load_canary_input_json,
    main,
    mann_whitney_u_test,
)


class TestMannWhitneyUMath(unittest.TestCase):
    def test_sample_size_under_20_raises(self) -> None:
        b = [1.0] * 19
        c = [1.0] * 20
        with self.assertRaises(ValueError) as cm:
            mann_whitney_u_test(b, c)
        self.assertIn("Insufficient sample size", str(cm.exception))

    def test_identical_distributions_yields_p_value_one(self) -> None:
        b = [float(x) for x in range(25)]
        c = [float(x) for x in range(25)]
        u, z, p = mann_whitney_u_test(b, c)
        self.assertEqual(z, 0.0)
        self.assertEqual(p, 1.0)

    def test_distinct_shifted_distributions_yields_small_p(self) -> None:
        b = [float(x) for x in range(20, 50)]
        c = [float(x + 50) for x in range(20, 50)]
        u, z, p = mann_whitney_u_test(b, c)
        self.assertGreater(z, 3.0)
        self.assertLess(p, 0.001)

    def test_tied_values_correction(self) -> None:
        # All identical values (pure ties)
        b = [5.0] * 25
        c = [5.0] * 25
        u, z, p = mann_whitney_u_test(b, c)
        self.assertEqual(z, 0.0)
        self.assertEqual(p, 1.0)


class TestCanaryEvaluationEngine(unittest.TestCase):
    def test_healthy_canary_advances_stage(self) -> None:
        # Both baseline and canary have identical latency distributions
        b_samples = [10.0 + (i % 3) * 0.1 for i in range(30)]
        c_samples = [10.0 + (i % 3) * 0.1 for i in range(30)]

        spec = {
            "latency_ms": {
                "direction": "LOWER_IS_BETTER",
                "critical": True,
                "weight": 2.0,
                "max_regression_pct": 5.0,
                "baseline_samples": b_samples,
                "canary_samples": c_samples,
            },
            "error_rate": {
                "direction": "LOWER_IS_BETTER",
                "critical": True,
                "weight": 1.0,
                "max_regression_pct": 0.0,
                "baseline_samples": [0.0] * 30,
                "canary_samples": [0.0] * 30,
            },
        }

        report = evaluate_canary("vqlake", spec, current_stage="5%")
        self.assertTrue(report.passed)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.decision, "ADVANCE_ROLLOUT_STAGE")
        self.assertEqual(report.next_stage, "25%")
        self.assertEqual(report.composite_score, 100.0)

    def test_critical_metric_latency_regression_rollbacks(self) -> None:
        # Baseline ~10ms, Canary ~50ms (severe degradation)
        b_samples = [10.0 + (i * 0.1) for i in range(30)]
        c_samples = [50.0 + (i * 0.1) for i in range(30)]

        spec = {
            "latency_ms": {
                "direction": "LOWER_IS_BETTER",
                "critical": True,
                "weight": 2.0,
                "max_regression_pct": 5.0,
                "baseline_samples": b_samples,
                "canary_samples": c_samples,
            }
        }

        report = evaluate_canary("botmart", spec, current_stage="25%")
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "ROLLBACK_CANARY")
        self.assertIsNone(report.next_stage)
        self.assertIn("latency_ms", report.critical_failures)

    def test_higher_is_better_throughput_regression(self) -> None:
        # Throughput: Baseline 1000 rps, Canary 200 rps (severe degradation)
        b_samples = [1000.0 + i for i in range(30)]
        c_samples = [200.0 + i for i in range(30)]

        spec = {
            "throughput_rps": {
                "direction": "HIGHER_IS_BETTER",
                "critical": True,
                "weight": 1.0,
                "max_regression_pct": 10.0,
                "baseline_samples": b_samples,
                "canary_samples": c_samples,
            }
        }

        report = evaluate_canary("idfc_dispute", spec, current_stage="1%")
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.decision, "ROLLBACK_CANARY")

    def test_non_critical_metric_below_pass_threshold_rollbacks(self) -> None:
        # 1 passed (weight 1), 1 non-critical failed (weight 9) -> score 10% < 90%
        healthy_b = [10.0 + i * 0.1 for i in range(30)]
        healthy_c = [10.0 + i * 0.1 for i in range(30)]

        bad_b = [10.0 + i * 0.1 for i in range(30)]
        bad_c = [100.0 + i * 0.1 for i in range(30)]

        spec = {
            "healthy_metric": {
                "direction": "LOWER_IS_BETTER",
                "critical": False,
                "weight": 1.0,
                "baseline_samples": healthy_b,
                "canary_samples": healthy_c,
            },
            "bad_metric": {
                "direction": "LOWER_IS_BETTER",
                "critical": False,
                "weight": 9.0,
                "baseline_samples": bad_b,
                "canary_samples": bad_c,
            },
        }

        report = evaluate_canary("portfolio", spec, current_stage="1%", pass_threshold=90.0)
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.composite_score, 10.0)
        self.assertEqual(report.decision, "ROLLBACK_CANARY")


class TestCLIContract(unittest.TestCase):
    def test_cli_healthy_exit_0(self) -> None:
        samples = [10.0 + (i % 2) * 0.1 for i in range(25)]
        payload = json.dumps({
            "service": "vqlake",
            "current_stage": "1%",
            "metrics": {
                "latency_ms": {
                    "direction": "LOWER_IS_BETTER",
                    "critical": True,
                    "baseline_samples": samples,
                    "canary_samples": samples,
                }
            },
        })
        code = main(["--input", payload])
        self.assertEqual(code, 0)

    def test_cli_healthy_json_exit_0(self) -> None:
        samples = [10.0 + (i % 2) * 0.1 for i in range(25)]
        payload = json.dumps({
            "service": "vqlake",
            "current_stage": "5%",
            "metrics": {
                "latency_ms": {
                    "direction": "LOWER_IS_BETTER",
                    "critical": True,
                    "baseline_samples": samples,
                    "canary_samples": samples,
                }
            },
        })
        stdout_capture = io.StringIO()
        with patch("sys.stdout", stdout_capture):
            code = main(["--input", payload, "--json"])
        self.assertEqual(code, 0)
        data = json.loads(stdout_capture.getvalue())
        self.assertTrue(data["passed"])
        self.assertEqual(data["decision"], "ADVANCE_ROLLOUT_STAGE")
        self.assertEqual(data["next_stage"], "25%")

    def test_cli_degraded_exit_1(self) -> None:
        b_samples = [10.0 + i for i in range(25)]
        c_samples = [100.0 + i for i in range(25)]
        payload = json.dumps({
            "service": "vqlake",
            "current_stage": "1%",
            "metrics": {
                "latency_ms": {
                    "direction": "LOWER_IS_BETTER",
                    "critical": True,
                    "baseline_samples": b_samples,
                    "canary_samples": c_samples,
                }
            },
        })
        code = main(["--input", payload])
        self.assertEqual(code, 1)

    def test_cli_insufficient_samples_exit_2(self) -> None:
        # n = 10 (< 20)
        payload = json.dumps({
            "service": "vqlake",
            "metrics": {
                "latency_ms": {
                    "baseline_samples": [1.0] * 10,
                    "canary_samples": [1.0] * 10,
                }
            },
        })
        code = main(["--input", payload])
        self.assertEqual(code, 2)

    def test_cli_missing_args_exit_2(self) -> None:
        code = main([])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
