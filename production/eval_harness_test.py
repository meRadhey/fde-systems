#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit and boundary test battery for production.eval_harness."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Dict
import unittest

from production.eval_harness import (
    atomic_write_json,
    compute_turn_cost,
    evaluate_golden_suite,
    main,
    matches_governance_pattern,
    validate_build_visibility,
    validate_session_title,
    validate_trajectory_steps,
    EvalHarnessReport,
)


class TestEvalHarnessUnits(unittest.TestCase):
    """Unit test battery for isolated components."""

    def test_governance_path_lock_matching(self) -> None:
        self.assertTrue(matches_governance_pattern("OWNERS"))
        self.assertTrue(matches_governance_pattern("production/OWNERS"))
        self.assertTrue(matches_governance_pattern("bin/piper"))
        self.assertTrue(matches_governance_pattern("production/agent_sandbox_gate.py"))
        self.assertTrue(matches_governance_pattern("production/sre_gates.py"))
        self.assertFalse(matches_governance_pattern("services/vqlake/ledger.py"))
        self.assertFalse(matches_governance_pattern("base/citc.py"))

    def test_session_title_validation(self) -> None:
        valid_title = "[production] CL_20261128_00000018 :: FEAT: golden-eval-and-trajectory-harness"
        self.assertTrue(validate_session_title(valid_title))
        self.assertFalse(validate_session_title("Untitled"))
        self.assertFalse(validate_session_title("Session Resume: random work"))
        self.assertFalse(validate_session_title("badly_formatted_title"))

    def test_build_visibility_validation(self) -> None:
        valid_bazel = "package(default_visibility = [\"//visibility:private\"])\n"
        invalid_bazel = "package(default_visibility = [\"//visibility:public\"])\n"
        self.assertTrue(validate_build_visibility(valid_bazel))
        self.assertFalse(validate_build_visibility(invalid_bazel))

    def test_finops_decimal_tier_switching(self) -> None:
        # 200,000 tokens normal tier
        cost_normal, tier_normal = compute_turn_cost("flash", 200000, 0, 1000, 0)
        self.assertEqual(tier_normal, "normal")
        self.assertEqual(cost_normal, Decimal("0.015300"))

        # 200,001 tokens long-context tier
        cost_long, tier_long = compute_turn_cost("flash", 200001, 0, 1000, 0)
        self.assertEqual(tier_long, "long_context")
        self.assertEqual(cost_long, Decimal("0.03060015"))

    def test_trajectory_loop_and_hop_cap(self) -> None:
        # Hop cap breach
        steps_many = [{"action": "cmd", "exit_code": 0, "error": ""} for _ in range(6)]
        res_hop = validate_trajectory_steps(steps_many, max_steps=5)
        self.assertFalse(res_hop.passed)
        self.assertEqual(res_hop.decision, "HOP_CAP_EXCEEDED")

        # Repetition loop breach (>=3 consecutive identical tool failures)
        steps_loop = [
            {"action": "cmd", "tool": "sh", "exit_code": 1, "error": "file not found"},
            {"action": "cmd", "tool": "sh", "exit_code": 1, "error": "file not found"},
            {"action": "cmd", "tool": "sh", "exit_code": 1, "error": "file not found"},
        ]
        res_loop = validate_trajectory_steps(steps_loop, max_steps=10, max_consecutive_tool_failures=3)
        self.assertFalse(res_loop.passed)
        self.assertEqual(res_loop.decision, "LOOP_DETECTED")

        # Clean trajectory
        steps_clean = [
            {"action": "cmd", "tool": "sh", "exit_code": 0, "error": ""},
            {"action": "cmd", "tool": "sh", "exit_code": 1, "error": "minor warning"},
            {"action": "cmd", "tool": "sh", "exit_code": 0, "error": ""},
        ]
        res_clean = validate_trajectory_steps(steps_clean, max_steps=10)
        self.assertTrue(res_clean.passed)
        self.assertEqual(res_clean.decision, "PASS")


class TestEvalHarnessCLIAndExitCodes(unittest.TestCase):
    """End-to-end boundary tests for Exit 0, Exit 1, and Exit 2."""

    def setUp(self) -> None:
        self.golden_dataset_path = Path(__file__).resolve().parent / "golden_evals.json"

    def test_cli_exit_0_on_golden_eval_dataset(self) -> None:
        """Exit 0 when all golden evals and trajectory bounds pass."""
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            report_out = tf.name

        try:
            code = main(["--dataset", str(self.golden_dataset_path), "--report-out", report_out, "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(os.path.isfile(report_out))
            out_data = json.loads(Path(report_out).read_text(encoding="utf-8"))
            self.assertIn("eval_suites", out_data)
            self.assertIn("golden_eval_suite", out_data["eval_suites"])
            self.assertEqual(out_data["eval_suites"]["golden_eval_suite"]["pass_rate"], 1.0)
        finally:
            if os.path.exists(report_out):
                os.unlink(report_out)

    def test_cli_exit_1_on_pass_rate_regression(self) -> None:
        """Exit 1 when pass-rate falls below minimum threshold."""
        bad_suite = {
            "suite_version": "2026.1",
            "min_pass_rate": 1.0,
            "max_p95_latency_ms": 100.0,
            "max_cost_usd": "1.00",
            "cases": [
                {
                    "id": "FAIL-001",
                    "category": "session_title_and_visibility",
                    "input_title": "Invalid Title",
                    "expected_valid": True,
                    "expected_exit_code": 0
                }
            ]
        }
        code = main(["--dataset", json.dumps(bad_suite)])
        self.assertEqual(code, 1)

    def test_cli_exit_1_on_trajectory_loop_breach(self) -> None:
        """Exit 1 when trajectory loop constraint is breached."""
        loop_suite = {
            "suite_version": "2026.1",
            "min_pass_rate": 1.0,
            "max_p95_latency_ms": 100.0,
            "max_cost_usd": "1.00",
            "cases": [
                {
                    "id": "LOOP-CASE",
                    "category": "trajectory_loop_and_hop",
                    "max_steps": 5,
                    "steps": [
                        {"tool": "patch", "exit_code": 1, "error": "fail"},
                        {"tool": "patch", "exit_code": 1, "error": "fail"},
                        {"tool": "patch", "exit_code": 1, "error": "fail"}
                    ],
                    "expected_decision": "PASS",
                    "expected_exit_code": 0
                }
            ]
        }
        code = main(["--dataset", json.dumps(loop_suite)])
        self.assertEqual(code, 1)

    def test_cli_exit_2_on_missing_dataset(self) -> None:
        """Exit 2 fail-closed on non-existent dataset file."""
        code = main(["--dataset", "/nonexistent/path/golden_evals.json"])
        self.assertEqual(code, 2)

    def test_cli_exit_2_on_corrupt_json(self) -> None:
        """Exit 2 fail-closed on corrupt JSON."""
        code = main(["--dataset", "{invalid-json: missing quotes}"])
        self.assertEqual(code, 2)

    def test_cli_exit_2_on_empty_cases_schema(self) -> None:
        """Exit 2 fail-closed when 'cases' is empty or invalid schema."""
        bad_schema = {"suite_version": "2026.1", "cases": []}
        code = main(["--dataset", json.dumps(bad_schema)])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
