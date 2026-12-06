#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for Google SRE Load Shedder & Adaptive Throttling."""

import json
from pathlib import Path
import subprocess
import sys
import unittest

from production.load_shedder import (
    CriticalityTier,
    ServerUtilization,
    calculate_rejection_probability,
    evaluate_load_shedder,
    evaluate_server_load_shedding,
    main,
    should_client_throttle,
)

PYTHON = sys.executable
REPO_ROOT = Path(__file__).resolve().parent.parent


class LoadShedderTest(unittest.TestCase):
    """Verifies Google SRE Ch. 21 client adaptive throttling and server load shedding."""

    def test_canonical_rejection_probability_formula(self):
        """P(reject) = max(0.0, (requests - K * accepts) / (requests + 1))."""
        # When accepts == requests / K, p = 0.0
        self.assertEqual(calculate_rejection_probability(requests=1000, accepts=500, k=2.0), 0.0)

        # When accepts > requests / K, p = 0.0
        self.assertEqual(calculate_rejection_probability(requests=1000, accepts=600, k=2.0), 0.0)

        # When accepts == 0, p -> ~1.0
        p_zero_accepts = calculate_rejection_probability(requests=999, accepts=0, k=2.0)
        self.assertAlmostEqual(p_zero_accepts, 999.0 / 1000.0)

        # Intermediate case: requests=1000, accepts=400, K=2.0 -> (1000 - 800) / 1001 ~ 0.1998
        p_mid = calculate_rejection_probability(requests=1000, accepts=400, k=2.0)
        self.assertAlmostEqual(p_mid, 200.0 / 1001.0, places=5)

    def test_client_adaptive_throttling_deterministic(self):
        """Tests deterministic PRNG seed and injected random_val."""
        # p_reject = 200 / 1001 ~ 0.1998
        throttled, p = should_client_throttle(requests=1000, accepts=400, k=2.0, random_val=0.10)
        self.assertTrue(throttled)
        self.assertAlmostEqual(p, 200.0 / 1001.0, places=5)

        throttled, p = should_client_throttle(requests=1000, accepts=400, k=2.0, random_val=0.30)
        self.assertFalse(throttled)

        # Reproducible PRNG seed
        t1, _ = should_client_throttle(requests=1000, accepts=400, k=2.0, rng_seed=42)
        t2, _ = should_client_throttle(requests=1000, accepts=400, k=2.0, rng_seed=42)
        self.assertEqual(t1, t2)

    def test_server_criticality_tiers_shedding_watermarks(self):
        """Verifies shedding order: SHEDDABLE_PLUS first, preserving CRITICAL_PLUS."""
        # Case 1: Healthy
        healthy_util = ServerUtilization(
            current_concurrency=50,
            max_concurrency=100,
            cpu_utilization_pct=40.0,
            cpu_watermark_pct=80.0,
            latency_ms=100.0,
            latency_watermark_ms=500.0,
        )
        for tier in CriticalityTier:
            shed, reason, sev = evaluate_server_load_shedding(tier, healthy_util)
            self.assertFalse(shed, f"Expected admitted for {tier} under healthy condition")
            self.assertEqual(sev, 0)

        # Case 2: Mild overload (CPU breached: 85% > 80%) -> Shed SHEDDABLE_PLUS only
        mild_util = ServerUtilization(
            current_concurrency=50,
            max_concurrency=100,
            cpu_utilization_pct=85.0,
            cpu_watermark_pct=80.0,
            latency_ms=100.0,
        )
        shed_sp, _, sev_sp = evaluate_server_load_shedding(CriticalityTier.SHEDDABLE_PLUS, mild_util)
        self.assertTrue(shed_sp)
        self.assertEqual(sev_sp, 1)

        shed_s, _, _ = evaluate_server_load_shedding(CriticalityTier.SHEDDABLE, mild_util)
        self.assertFalse(shed_s)
        shed_c, _, _ = evaluate_server_load_shedding(CriticalityTier.CRITICAL, mild_util)
        self.assertFalse(shed_c)
        shed_cp, _, _ = evaluate_server_load_shedding(CriticalityTier.CRITICAL_PLUS, mild_util)
        self.assertFalse(shed_cp)

        # Case 3: Moderate overload (Concurrency 110 > 100, CPU 85% > 80%) -> Shed SHEDDABLE_PLUS and SHEDDABLE
        mod_util = ServerUtilization(
            current_concurrency=110,
            max_concurrency=100,
            cpu_utilization_pct=85.0,
            cpu_watermark_pct=80.0,
            latency_ms=100.0,
        )
        self.assertTrue(evaluate_server_load_shedding(CriticalityTier.SHEDDABLE_PLUS, mod_util)[0])
        self.assertTrue(evaluate_server_load_shedding(CriticalityTier.SHEDDABLE, mod_util)[0])
        self.assertFalse(evaluate_server_load_shedding(CriticalityTier.CRITICAL, mod_util)[0])
        self.assertFalse(evaluate_server_load_shedding(CriticalityTier.CRITICAL_PLUS, mod_util)[0])

        # Case 4: Severe overload (All 3 breached) -> Shed SHEDDABLE_PLUS, SHEDDABLE, CRITICAL; Preserve CRITICAL_PLUS
        sev_util = ServerUtilization(
            current_concurrency=160,
            max_concurrency=100,
            cpu_utilization_pct=95.0,
            cpu_watermark_pct=80.0,
            latency_ms=800.0,
            latency_watermark_ms=500.0,
        )
        self.assertTrue(evaluate_server_load_shedding(CriticalityTier.SHEDDABLE_PLUS, sev_util)[0])
        self.assertTrue(evaluate_server_load_shedding(CriticalityTier.SHEDDABLE, sev_util)[0])
        self.assertTrue(evaluate_server_load_shedding(CriticalityTier.CRITICAL, sev_util)[0])
        self.assertFalse(evaluate_server_load_shedding(CriticalityTier.CRITICAL_PLUS, sev_util)[0])

    def test_cli_contract_exit_codes(self):
        """CLI: Exit 0 (healthy), Exit 1 (shedding active), Exit 2 (bad schema)."""
        # Exit 0: Healthy telemetry
        healthy_telemetry = {
            "service": "vqlake",
            "client_adaptive_throttling": {"requests": 1000, "accepts": 600, "k_multiplier": 2.0},
            "server_load_shedding": {
                "current_concurrency": 40,
                "max_concurrency": 100,
                "cpu_utilization_pct": 50.0,
                "request_tier": "CRITICAL",
            },
        }
        res_0 = subprocess.run(
            [PYTHON, "-m", "production.load_shedder", "--telemetry", json.dumps(healthy_telemetry), "--json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_0.returncode, 0, f"Expected Exit 0, got {res_0.returncode}")
        data_0 = json.loads(res_0.stdout)
        self.assertTrue(data_0["passed"])
        self.assertEqual(data_0["exit_code"], 0)

        # Exit 1: Overload shedding active (requests=1000, accepts=400 -> p_reject > 0)
        overload_telemetry = {
            "service": "vqlake",
            "client_adaptive_throttling": {"requests": 1000, "accepts": 400, "k_multiplier": 2.0},
        }
        res_1 = subprocess.run(
            [PYTHON, "-m", "production.load_shedder", "--telemetry", json.dumps(overload_telemetry), "--json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_1.returncode, 1, f"Expected Exit 1, got {res_1.returncode}")
        data_1 = json.loads(res_1.stdout)
        self.assertFalse(data_1["passed"])
        self.assertEqual(data_1["exit_code"], 1)

        # Exit 2: Malformed JSON
        res_2 = subprocess.run(
            [PYTHON, "-m", "production.load_shedder", "--telemetry", "{bad_json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_2.returncode, 2, f"Expected Exit 2, got {res_2.returncode}")


if __name__ == "__main__":
    unittest.main()
