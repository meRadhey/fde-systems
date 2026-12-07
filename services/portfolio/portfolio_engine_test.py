# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for services.portfolio.portfolio_engine."""

from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from services.portfolio.models import PortfolioSnapshot
from services.portfolio.portfolio_engine import (
    execute_portfolio_valuation,
    main,
)


class PortfolioEngineTest(unittest.TestCase):
    """Deterministic tests for Portfolio Engine execution, exit codes, and telemetry."""

    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parent.parent.parent
        self.fixtures_dir = Path(__file__).resolve().parent / "fixtures"
        self.golden_path = self.fixtures_dir / "golden_portfolio.json"
        self.now_utc = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    def test_golden_portfolio_passes_exit_0(self) -> None:
        """Golden portfolio fixture evaluates cleanly with Exit 0."""
        with open(self.golden_path, encoding="utf-8") as f:
            data = json.load(f)
        snapshot = PortfolioSnapshot(**data)
        exit_code, metrics, violations = execute_portfolio_valuation(snapshot, self.now_utc)
        self.assertEqual(exit_code, 0)
        self.assertEqual(len(violations), 0)
        self.assertEqual(metrics.total_networth, Decimal("1845000.00"))

    def test_concentration_limit_breach_fails_exit_1(self) -> None:
        """Concentration limit breach causes policy breach with Exit 1."""
        with open(self.golden_path, encoding="utf-8") as f:
            data = json.load(f)
        snapshot = PortfolioSnapshot(**data)
        # Golden portfolio has PARAG_PARIKH at ~27.10% and HDFCBANK at ~18.97%
        # If threshold is 15.00%, it must breach with Exit 1
        exit_code, metrics, violations = execute_portfolio_valuation(
            snapshot, self.now_utc, max_concentration_pct=Decimal("15.00")
        )
        self.assertEqual(exit_code, 1)
        self.assertTrue(any("concentration exceeds" in v for v in violations))

    def test_cli_main_exit_0_and_telemetry(self) -> None:
        """CLI main executes with Exit 0 and records telemetry."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            out_file = tmp_root / "valuation_report.json"
            exit_code = main([
                "--snapshot-file", str(self.golden_path),
                "--output-file", str(out_file),
                "--repo-root", str(tmp_root),
                "--cl-id", "CL_20261128_TEST",
            ])
            self.assertEqual(exit_code, 0)
            self.assertTrue(out_file.is_file())

            # Verify telemetry was recorded
            telemetry_path = tmp_root / ".citc" / "session_usage.jsonl"
            self.assertTrue(telemetry_path.is_file())
            content = telemetry_path.read_text(encoding="utf-8")
            self.assertIn("portfolio_runtime_execution", content)
            self.assertIn("CL_20261128_TEST", content)

    def test_cli_main_invalid_json_fails_exit_2(self) -> None:
        """CLI main with corrupt JSON fails with Exit 2."""
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".json") as tf:
            tf.write("NOT_JSON")
            tf_name = tf.name
        try:
            exit_code = main(["--snapshot-file", tf_name])
            self.assertEqual(exit_code, 2)
        finally:
            Path(tf_name).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
