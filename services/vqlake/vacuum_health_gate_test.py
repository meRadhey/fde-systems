#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Offline hermetic tests for services/vqlake/vacuum_health_gate.py."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.vqlake.vacuum_health_gate import (
    MAX_RETRIES,
    VacuumHealthReport,
    evaluate_vacuum_health_gate,
)


class TestVacuumHealthGate(unittest.TestCase):
    """Hermetic (--disable-socket) 0/1 gate tests with Tier-2 Money Slack & rollback guards."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.tmpdir.name) / "repo"
        (self.repo_root / ".agents").mkdir(parents=True, exist_ok=True)
        (self.repo_root / ".agents" / "zoho_config.json").write_text(
            json.dumps({"organization_id": "60080222917", "api_base": "https://www.zohoapis.in/books/v3"}),
            encoding="utf-8",
        )
        (self.repo_root / ".agents" / "slack_config.json").write_text(
            json.dumps({"channel_ids": {"vqlake": "C0AD21EQZQB"}}),
            encoding="utf-8",
        )
        self.db_path = Path(self.tmpdir.name) / "pincode_directory.db"

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_healthy_gate_returns_exit_0_without_dispatching_healer(self) -> None:
        """Positive (Exit 0): Valid Zoho credentials, live creator, and 500088 cache return Exit 0."""
        healer_mock = MagicMock()
        secrets = {"ZOHO_ACCESS_TOKEN": "1000.test_zoho_token"}

        report = evaluate_vacuum_health_gate(
            repo_root=self.repo_root,
            db_path=self.db_path,
            pincode="500088",
            secret_getter=lambda k: secrets.get(k, ""),
            rollback_verifier=lambda _root: True,
            healer_dispatcher=healer_mock,
        )

        self.assertIsInstance(report, VacuumHealthReport)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.status, "HEALTHY")
        self.assertTrue(report.zoho_credentials_ok)
        self.assertTrue(report.zoho_creator_live)
        self.assertTrue(report.pincode_cache_ok)
        self.assertFalse(report.heal_dispatched)
        healer_mock.assert_not_called()

    def test_missing_zoho_credentials_dispatches_bounded_healer_when_slack_and_rollback_verified(self) -> None:
        """Negative (Exit 1): Missing Zoho org_id/token dispatches headless_healer (MAX_RETRIES=2) when guards pass."""
        (self.repo_root / ".agents" / "zoho_config.json").unlink()
        healer_mock = MagicMock(return_value={"exit_code": 0, "attempts": 1})

        report = evaluate_vacuum_health_gate(
            repo_root=self.repo_root,
            db_path=self.db_path,
            pincode="500088",
            secret_getter=lambda _k: "",
            rollback_verifier=lambda _root: True,
            healer_dispatcher=healer_mock,
        )

        self.assertEqual(MAX_RETRIES, 2)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.status, "UNHEALTHY_HEAL_DISPATCHED")
        self.assertFalse(report.zoho_credentials_ok)
        self.assertTrue(report.slack_channel_verified)
        self.assertEqual(report.tier2_money_slack_channel, "C0AD21EQZQB")
        self.assertTrue(report.rollback_verified)
        self.assertEqual(report.rollback_cmd, "git revert HEAD")
        self.assertTrue(report.heal_dispatched)
        self.assertFalse(report.heal_blocked)
        self.assertEqual(report.max_retries, 2)
        healer_mock.assert_called_once()
        _, kwargs = healer_mock.call_args
        self.assertEqual(kwargs.get("max_retries"), 2)

    def test_missing_slack_channel_blocks_autonomous_heal_fail_closed(self) -> None:
        """Negative (Exit 1): Missing Tier-2 Money Slack channel blocks autonomous heal (fail-closed)."""
        (self.repo_root / ".agents" / "zoho_config.json").unlink()
        healer_mock = MagicMock()

        with patch("services.vqlake.vacuum_health_gate.resolve_vqlake_slack_channel", return_value=""):
            report = evaluate_vacuum_health_gate(
                repo_root=self.repo_root,
                db_path=self.db_path,
                pincode="500088",
                secret_getter=lambda _k: "",
                rollback_verifier=lambda _root: True,
                healer_dispatcher=healer_mock,
            )

        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.status, "FAIL_CLOSED_HEAL_BLOCKED")
        self.assertFalse(report.slack_channel_verified)
        self.assertFalse(report.heal_dispatched)
        self.assertTrue(report.heal_blocked)
        healer_mock.assert_not_called()

    def test_unverified_rollback_blocks_autonomous_heal_fail_closed(self) -> None:
        """Negative (Exit 1): Failed git revert HEAD verification blocks autonomous heal (fail-closed)."""
        (self.repo_root / ".agents" / "zoho_config.json").unlink()
        healer_mock = MagicMock()

        report = evaluate_vacuum_health_gate(
            repo_root=self.repo_root,
            db_path=self.db_path,
            pincode="500088",
            secret_getter=lambda _k: "",
            rollback_verifier=lambda _root: False,
            healer_dispatcher=healer_mock,
        )

        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.status, "FAIL_CLOSED_HEAL_BLOCKED")
        self.assertFalse(report.rollback_verified)
        self.assertFalse(report.heal_dispatched)
        self.assertTrue(report.heal_blocked)
        healer_mock.assert_not_called()

    def test_unknown_pincode_triggers_exit_1_hold_and_guarded_heal(self) -> None:
        """Negative (Exit 1): Unknown pincode fails health gate with Exit 1."""
        healer_mock = MagicMock(return_value={"exit_code": 0, "attempts": 1})
        secrets = {"ZOHO_ACCESS_TOKEN": "1000.test_zoho_token"}

        report = evaluate_vacuum_health_gate(
            repo_root=self.repo_root,
            db_path=self.db_path,
            pincode="999999",
            secret_getter=lambda k: secrets.get(k, ""),
            rollback_verifier=lambda _root: True,
            healer_dispatcher=healer_mock,
        )

        self.assertEqual(report.exit_code, 1)
        self.assertFalse(report.pincode_cache_ok)
        self.assertTrue(report.heal_dispatched)

    def test_cli_json_flag_outputs_valid_json_and_exit_code(self) -> None:
        """CLI supports --json and exits 1 when credentials are missing."""
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "services.vqlake.vacuum_health_gate",
                "--repo-root",
                str(self.repo_root),
                "--db-path",
                str(self.db_path),
                "--json",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["exit_code"], 1)
        self.assertEqual(payload["max_retries"], 2)


if __name__ == "__main__":
    unittest.main()
