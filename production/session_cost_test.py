#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic Unit Tests for SRE & FinOps GenAI Session Cost Engine."""

from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from production.session_cost import (
    DEFAULT_MAX_BUDGET_USD,
    DEFAULT_USD_TO_INR,
    LONG_CONTEXT_THRESHOLD,
    MODEL_PRICING_CATALOG,
    SessionCostReport,
    TurnUsageEntry,
    append_turn_usage,
    audit_ledger_integrity,
    compute_session_cost,
    compute_turn_hash,
    record_turn_usage,
    resolve_model_tier,
)


class TestModelTierResolution(unittest.TestCase):
    """Validates model identifier normalization and tier resolution."""

    def test_known_models(self):
        cases = [
            ("gemini-3.8-flash", "flash"),
            ("gemini-2.5-flash", "flash"),
            ("gemini-2.0-flash-exp", "flash"),
            ("gemini-3.5-flash-lite", "flash-lite"),
            ("flash-lite", "flash-lite"),
            ("gemini-3.1-pro", "pro"),
            ("gemini-2.5-pro", "pro"),
            ("pro", "pro"),
            ("argon", "pro"),
            ("hydrogen", "flash"),
        ]
        for model_id, expected_tier in cases:
            with self.subTest(model_id=model_id):
                self.assertEqual(resolve_model_tier(model_id), expected_tier)

    def test_unknown_models(self):
        self.assertIsNone(resolve_model_tier("unknown-unsupported-model"))
        self.assertIsNone(resolve_model_tier(""))
        self.assertIsNone(resolve_model_tier(None))


class TestCostCalculationPrecision(unittest.TestCase):
    """Validates exact Decimal arithmetic and micro-USD precision."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="fde_cost_test_")
        self.ledger_path = Path(self.test_dir) / "session_usage.jsonl"

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_exact_flash_normal_tier_pricing(self):
        # 50,000 uncached input @ $0.075/1M = $0.003750
        # 50,000 cached input @ $0.01875/1M = $0.0009375
        # 10,000 output @ $0.30/1M = $0.003000
        # 10,000 thinking @ $0.30/1M = $0.003000
        # Total USD = $0.010688 (rounded to micro-USD)
        record_turn_usage(
            ledger_path=self.ledger_path,
            model="gemini-3.8-flash",
            uncached_input_tokens=50_000,
            cached_input_tokens=50_000,
            output_tokens=10_000,
            thinking_tokens=10_000,
        )
        report = compute_session_cost(self.ledger_path, max_budget_usd=Decimal("2.00"))
        self.assertEqual(report.exit_code, 0)
        self.assertFalse(report.budget_breached)
        self.assertEqual(report.cost_usd, Decimal("0.010688"))
        # INR: 0.010688 * 86.50 = 0.924512 -> rounded to 0.92
        self.assertEqual(report.cost_inr, Decimal("0.92"))
        self.assertEqual(report.cumulative_tokens, 120_000)
        # compute_tokens: 50k + 0.25*50k + 4*(10k+10k) = 50k + 12.5k + 80k = 142.5k -> 0.1425 mol
        self.assertEqual(report.compute_mol, Decimal("0.1425"))
        self.assertEqual(report.raw_mol, Decimal("0.1200"))

    def test_cache_discount_math(self):
        # 100,000 cache read is $0.001875 vs uncached $0.007500 -> exactly 75% discount
        record_turn_usage(
            ledger_path=self.ledger_path,
            model="flash",
            uncached_input_tokens=0,
            cached_input_tokens=100_000,
            output_tokens=0,
            thinking_tokens=0,
        )
        report = compute_session_cost(self.ledger_path)
        self.assertEqual(report.cost_usd, Decimal("0.001875"))

    def test_long_context_boundary(self):
        # Boundary is 200,000 tokens
        # 1. Exactly 200,000 tokens -> normal tier ($0.075 / 1M)
        record_turn_usage(
            ledger_path=self.ledger_path,
            model="flash",
            uncached_input_tokens=200_000,
            cached_input_tokens=0,
            output_tokens=0,
            thinking_tokens=0,
        )
        report_normal = compute_session_cost(self.ledger_path)
        # 200,000 * 0.075 / 1M = 0.015000 USD
        self.assertEqual(report_normal.cost_usd, Decimal("0.015000"))

        # 2. Reset and test 200,001 tokens -> long tier ($0.15 / 1M)
        self.ledger_path.unlink()
        record_turn_usage(
            ledger_path=self.ledger_path,
            model="flash",
            uncached_input_tokens=200_001,
            cached_input_tokens=0,
            output_tokens=0,
            thinking_tokens=0,
        )
        report_long = compute_session_cost(self.ledger_path)
        # 200,001 * 0.15 / 1M = 0.03000015 -> 0.030000 USD
        self.assertEqual(report_long.cost_usd, Decimal("0.030000"))


class TestBudgetAndIntegrityGates(unittest.TestCase):
    """Validates budget breach (Exit 1) and tamper detection (Exit 1)."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="fde_budget_test_")
        self.ledger_path = Path(self.test_dir) / "session_usage.jsonl"

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_budget_breach_returns_exit_1(self):
        # Budget cap is $1.00 USD
        # 1M Pro output @ $5.00 / 1M -> $5.00 USD cost > $1.00 budget
        record_turn_usage(
            ledger_path=self.ledger_path,
            model="gemini-3.1-pro",
            uncached_input_tokens=0,
            cached_input_tokens=0,
            output_tokens=1_000_000,
            thinking_tokens=0,
        )
        report = compute_session_cost(self.ledger_path, max_budget_usd=Decimal("1.00"))
        self.assertTrue(report.budget_breached)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.cost_usd, Decimal("5.000000"))
        self.assertEqual(report.budget_remaining_usd, Decimal("-4.000000"))

    def test_hash_chain_tamper_detection(self):
        # Record 2 valid turns
        record_turn_usage(self.ledger_path, "flash", 1000, 0, 50, 0)
        record_turn_usage(self.ledger_path, "flash", 2000, 0, 100, 0)

        # Integrity verified before tamper
        code, msg = audit_ledger_integrity(self.ledger_path)
        self.assertEqual(code, 0)

        # Tamper line 1 in ledger
        with open(self.ledger_path, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f]
        tampered_entry = json.loads(lines[0])
        tampered_entry["uncached_input_tokens"] = 999999  # Tampered
        lines[0] = json.dumps(tampered_entry)
        with open(self.ledger_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

        # Integrity audit must catch tamper
        tamper_code, tamper_reason = audit_ledger_integrity(self.ledger_path)
        self.assertEqual(tamper_code, 1)
        self.assertIn("Tampered payload", tamper_reason)

        # compute_session_cost returns Exit 1 on tampered chain
        report = compute_session_cost(self.ledger_path)
        self.assertEqual(report.exit_code, 1)
        self.assertFalse(report.integrity_verified)


class TestFailClosedEdgeCases(unittest.TestCase):
    """Validates corrupt JSON, negative tokens, and unknown model fail-closed (Exit 2)."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="fde_failclosed_test_")
        self.ledger_path = Path(self.test_dir) / "session_usage.jsonl"

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_negative_tokens_rejected_on_record(self):
        with self.assertRaises(ValueError):
            record_turn_usage(self.ledger_path, "flash", -10, 0, 0, 0)

    def test_unknown_model_rejected_on_record(self):
        with self.assertRaises(ValueError):
            record_turn_usage(self.ledger_path, "nonexistent-model", 100, 0, 0, 0)

    def test_corrupt_json_in_ledger_returns_exit_2(self):
        self.ledger_path.write_text("{ corrupt json line ::: ", encoding="utf-8")
        report = compute_session_cost(self.ledger_path)
        self.assertEqual(report.exit_code, 2)

    def test_cli_execution_contract(self):
        # 1. Record via CLI
        cmd_rec = [
            sys.executable,
            "-m",
            "production.session_cost",
            "--ledger",
            str(self.ledger_path),
            "record",
            "--model",
            "gemini-3.8-flash",
            "--uncached-in",
            "10000",
            "--out",
            "500",
        ]
        res_rec = subprocess.run(cmd_rec, capture_output=True, text=True)
        self.assertEqual(res_rec.returncode, 0)

        # 2. Audit via CLI with JSON output
        cmd_audit = [
            sys.executable,
            "-m",
            "production.session_cost",
            "--ledger",
            str(self.ledger_path),
            "--max-budget-usd",
            "2.00",
            "--json",
        ]
        res_audit = subprocess.run(cmd_audit, capture_output=True, text=True)
        self.assertEqual(res_audit.returncode, 0)
        out_json = json.loads(res_audit.stdout)
        self.assertEqual(out_json["cumulative_tokens"], 10500)
        self.assertFalse(out_json["budget_breached"])


class TestAppendTurnUsage(unittest.TestCase):
    """Hermetic unit tests for append_turn_usage live append, sync, and boundary gates."""

    def setUp(self) -> None:
        self.test_dir = tempfile.mkdtemp(prefix="fde_append_usage_test_")
        self.ledger_path = Path(self.test_dir) / "session_usage.jsonl"
        self.active_session_path = Path(self.test_dir) / "active_session.json"
        # Seed active session state
        initial_sess = {
            "session_title": "[production] CL_20261130_00000001 :: HARDEN: test-session",
            "cl_id": "CL_20261130_00000001",
            "service": "production",
            "change_type": "HARDEN",
            "cumulative_tokens": 0,
            "cost_usd": 0.0,
            "budget_remaining_usd": 2.0,
        }
        self.active_session_path.write_text(json.dumps(initial_sess, indent=2), encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_append_turn_usage_live_append_and_active_session_sync(self):
        """Exit 0: Normal append updates ledger with SHA-256 hash and syncs active_session.json."""
        code, entry, rep = append_turn_usage(
            ledger_path=self.ledger_path,
            model="gemini-3.8-flash",
            uncached_input_tokens=1000,
            cached_input_tokens=200,
            output_tokens=100,
            thinking_tokens=50,
            active_session_path=self.active_session_path,
        )
        self.assertEqual(code, 0)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.turn_index, 1)
        self.assertEqual(len(entry.hash), 64)

        # Verify active_session.json sync
        with open(self.active_session_path, "r", encoding="utf-8") as f:
            synced = json.load(f)
        self.assertEqual(synced["cumulative_tokens"], 1350)
        self.assertAlmostEqual(synced["cost_usd"], float(rep.cost_usd), places=6)
        self.assertAlmostEqual(synced["budget_remaining_usd"], float(rep.budget_remaining_usd), places=4)

    def test_append_turn_usage_200k_boundary_warning_exit_1(self):
        """Exit 1: 199,999 tokens passes (Exit 0); 200,001 triggers CONTEXT_BLOAT_RESET_REQUIRED (Exit 1)."""
        # Step 1: 199,999 tokens -> Exit 0
        code1, entry1, rep1 = append_turn_usage(
            ledger_path=self.ledger_path,
            model="gemini-3.8-flash",
            uncached_input_tokens=199_999,
            active_session_path=self.active_session_path,
        )
        self.assertEqual(code1, 0)
        self.assertEqual(rep1.cumulative_tokens, 199_999)

        # Step 2: Add 2 tokens -> 200,001 tokens >= 200,000 threshold -> Exit 1
        code2, entry2, rep2 = append_turn_usage(
            ledger_path=self.ledger_path,
            model="gemini-3.8-flash",
            uncached_input_tokens=2,
            active_session_path=self.active_session_path,
        )
        self.assertEqual(code2, 1)
        self.assertEqual(rep2.cumulative_tokens, 200_001)

    def test_append_turn_usage_turn_limit_18_exit_1(self):
        """Exit 1: Turn count reaching 18 triggers reset warning (Exit 1)."""
        for i in range(1, 18):
            code, _, _ = append_turn_usage(
                ledger_path=self.ledger_path,
                model="deterministic",
                uncached_input_tokens=0,
                active_session_path=self.active_session_path,
            )
            self.assertEqual(code, 0, f"Turn {i} should pass")

        # 18th turn triggers reset requirement
        code18, entry18, rep18 = append_turn_usage(
            ledger_path=self.ledger_path,
            model="deterministic",
            uncached_input_tokens=0,
            active_session_path=self.active_session_path,
        )
        self.assertEqual(code18, 1)
        self.assertEqual(rep18.turns_recorded, 18)

    def test_append_turn_usage_budget_exhaustion_exit_1(self):
        """Exit 1: Budget exhaustion triggers Exit 1."""
        code, entry, rep = append_turn_usage(
            ledger_path=self.ledger_path,
            model="pro",
            uncached_input_tokens=2_000_000,  # 2M * $1.25 = $2.50 > $2.00
            active_session_path=self.active_session_path,
            max_budget_usd=Decimal("2.00"),
        )
        self.assertEqual(code, 1)
        self.assertTrue(rep.budget_breached)

    def test_append_turn_usage_corrupt_jsonl_exit_2(self):
        """Exit 2: Corrupt JSON in ledger fails closed (Exit 2)."""
        self.ledger_path.write_text("{ corrupt line :::\n", encoding="utf-8")
        code, entry, rep = append_turn_usage(
            ledger_path=self.ledger_path,
            model="flash",
            uncached_input_tokens=100,
            active_session_path=self.active_session_path,
        )
        self.assertEqual(code, 2)

    def test_append_turn_usage_negative_tokens_exit_2(self):
        """Exit 2: Negative tokens fail closed (Exit 2)."""
        code, entry, rep = append_turn_usage(
            ledger_path=self.ledger_path,
            model="flash",
            uncached_input_tokens=-50,
            active_session_path=self.active_session_path,
        )
        self.assertEqual(code, 2)


class TestSessionCostModelRouterIntegration(unittest.TestCase):
    """Integration tests verifying session_cost long-context threshold & tiering for model_router."""

    def setUp(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            self.ledger_path = Path(f.name)

    def tearDown(self) -> None:
        if self.ledger_path.exists():
            self.ledger_path.unlink()

    def test_long_context_pricing_threshold(self) -> None:
        """Verifies input tokens > 200,000 automatically triggers long-context rate tier."""
        from production.session_cost import record_turn_usage, compute_session_cost

        # Normal rate turn: 100k tokens pro tier = $0.125
        record_turn_usage(
            ledger_path=self.ledger_path,
            model="pro",
            uncached_input_tokens=100_000,
            cached_input_tokens=0,
            output_tokens=0,
            thinking_tokens=0,
        )
        report_normal = compute_session_cost(self.ledger_path)
        self.assertEqual(str(report_normal.cost_usd), "0.125000")

        # Clear and record long-context turn (> 200k tokens): 200,001 tokens pro tier long rate $2.50/M
        self.ledger_path.write_text("")
        record_turn_usage(
            ledger_path=self.ledger_path,
            model="pro",
            uncached_input_tokens=200_001,
            cached_input_tokens=0,
            output_tokens=0,
            thinking_tokens=0,
        )
        report_long = compute_session_cost(self.ledger_path)
        # 200,001 * 2.50 / 1,000,000 = 0.5000025 -> 0.500003
        self.assertEqual(str(report_long.cost_usd), "0.500003")

    def test_repair_session_ledger_fixes_broken_chain(self) -> None:
        """Verifies repair_session_ledger re-chains duplicate/non-monotonic turn indices."""
        from production.session_cost import (
            audit_ledger_integrity,
            record_turn_usage,
            repair_session_ledger,
        )

        record_turn_usage(self.ledger_path, model="flash", uncached_input_tokens=100)
        record_turn_usage(self.ledger_path, model="flash", uncached_input_tokens=200)
        # Corrupt line 2 turn_index to simulate concurrent write collision
        lines = self.ledger_path.read_text(encoding="utf-8").splitlines()
        second = json.loads(lines[1])
        second["turn_index"] = 1
        lines[1] = json.dumps(second)
        self.ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        code_bad, _ = audit_ledger_integrity(self.ledger_path)
        self.assertEqual(code_bad, 1)

        ok, _ = repair_session_ledger(self.ledger_path)
        self.assertTrue(ok)
        code_ok, _ = audit_ledger_integrity(self.ledger_path)
        self.assertEqual(code_ok, 0)


if __name__ == "__main__":
    unittest.main()
