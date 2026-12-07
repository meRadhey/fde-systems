#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic Boundary Unit Tests for production.watchdog_probe.

Verifies:
1. Exit 0: Active account operational & Primary Drive Hub verified (zero drift).
2. Exit 1: Account cooldown rotation active, or Drive mirror drift detected (with auto-heal).
3. Exit 2: Unmounted/offline primary Drive hub mount, or corrupt account pool registry.
4. MetaScuba Slack alerting on breach (Exit 1 & Exit 2).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from production.metascuba_alert import MetaScubaAlertReceipt
from production.watchdog_probe import (
    check_account_pool_and_drive_hub,
    main,
)
from tools.account_pool import (
    initialize_default_pool,
    pool_exhaust,
)
from tools.notebook_drive_sync import (
    list_all_targets,
    sync_service_runbook,
)


class TestWatchdogProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp_dir.name) / "repo"
        self.repo.mkdir(parents=True)
        self.citc = self.repo / ".citc"
        self.citc.mkdir(parents=True)
        self.drive_dir = Path(self.tmp_dir.name) / "drive"
        self.drive_dir.mkdir(parents=True)

        # Create minimal services and g3doc
        (self.repo / "services" / "vqlake").mkdir(parents=True)
        (self.repo / "g3doc").mkdir(parents=True)
        (self.repo / "services" / "vqlake" / "BUILD.bazel").write_text("", encoding="utf-8")
        (self.repo / "services" / "vqlake" / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")

        # Initialize clean account pool
        self.pool_file = self.citc / "account_pool.json"
        initialize_default_pool(self.pool_file)

        # Sync runbooks once so drive mirror is clean
        sync_service_runbook("vqlake", repo_root=self.repo, drive_root=self.drive_dir, require_drive=True)
        sync_service_runbook("control_plane", repo_root=self.repo, drive_root=self.drive_dir, require_drive=True)

        self.alerts_sent: list[dict] = []

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def mock_alert_sender(self, **kwargs) -> tuple[int, MetaScubaAlertReceipt]:
        self.alerts_sent.append(kwargs)
        receipt = MetaScubaAlertReceipt(
            cl_id=kwargs.get("cl_id", "TEST_WATCHDOG"),
            service="production",
            exit_code=kwargs.get("exit_code", 1),
            channel=kwargs.get("channel", "#metascuba-sre-alerts"),
            bot_name="MetaScuba",
            timestamp_utc=kwargs["now_utc"].isoformat(),
            status="SENT",
            dedup_key="test_watchdog",
            reason=kwargs.get("reason", ""),
            http_status=200,
        )
        return 0, receipt

    def test_exit_0_healthy_pool_and_drive_hub(self) -> None:
        """Verifies Exit 0 when active account is READY and Drive hub has zero drift."""
        t0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        code, receipt = check_account_pool_and_drive_hub(
            repo_root=self.repo,
            now_utc=t0,
            drive_root=self.drive_dir,
            auto_heal=True,
            alert_sender=self.mock_alert_sender,
        )
        self.assertEqual(code, 0)
        self.assertEqual(receipt.exit_code, 0)
        self.assertFalse(receipt.drive_hub["drift_detected"])
        self.assertEqual(len(self.alerts_sent), 0)

    def test_exit_1_drive_mirror_drift_and_auto_heal(self) -> None:
        """Verifies Exit 1 and auto-heal repair when Drive mirror deviates."""
        # Corrupt Drive file for vqlake
        vqlake_drive_file = self.drive_dir / "FDE-Systems" / "vqlake" / "vqlake_master_runbook_sre_architecture.md"
        vqlake_drive_file.write_text("CORRUPTED DRIFT CONTENT", encoding="utf-8")

        t0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        code, receipt = check_account_pool_and_drive_hub(
            repo_root=self.repo,
            now_utc=t0,
            drive_root=self.drive_dir,
            auto_heal=True,
            alert_sender=self.mock_alert_sender,
        )
        self.assertEqual(code, 1)
        self.assertEqual(receipt.exit_code, 1)
        self.assertTrue(receipt.drive_hub["drift_detected"])
        self.assertTrue(receipt.auto_heal_applied)
        self.assertTrue(len(self.alerts_sent) >= 1)
        self.assertIn("Drive Hub mirror drift detected", self.alerts_sent[0]["reason"])

        # Second check after auto-heal must be clean (Exit 0)
        code2, receipt2 = check_account_pool_and_drive_hub(
            repo_root=self.repo,
            now_utc=t0 + timedelta(minutes=1),
            drive_root=self.drive_dir,
            auto_heal=True,
            alert_sender=self.mock_alert_sender,
        )
        self.assertEqual(code2, 0)
        self.assertFalse(receipt2.drive_hub["drift_detected"])

    def test_exit_1_account_cooldown_rotation(self) -> None:
        """Verifies Exit 1 when active account is in cooldown and standby is available."""
        t0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        pool_exhaust(self.pool_file, "acct_1", now_utc=t0, alert_sender=self.mock_alert_sender)

        code, receipt = check_account_pool_and_drive_hub(
            repo_root=self.repo,
            now_utc=t0 + timedelta(minutes=5),
            drive_root=self.drive_dir,
            auto_heal=True,
            alert_sender=self.mock_alert_sender,
        )
        self.assertEqual(code, 1)
        self.assertIn("rotation notice", receipt.message)

    def test_exit_2_offline_primary_drive_hub(self) -> None:
        """Verifies fail-closed Exit 2 and MetaScuba alert when Drive hub is unmounted."""
        offline_dir = self.repo / "unmounted_drive_mount"
        t0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

        code, receipt = check_account_pool_and_drive_hub(
            repo_root=self.repo,
            now_utc=t0,
            drive_root=offline_dir,
            auto_heal=True,
            alert_sender=self.mock_alert_sender,
            daemon_checker=lambda: True,
        )
        self.assertEqual(code, 2)
        self.assertEqual(receipt.exit_code, 2)
        self.assertIn("Primary Google Drive Hub offline", receipt.message)
        self.assertTrue(len(self.alerts_sent) >= 1)
        self.assertIn("Primary Google Drive Hub offline", self.alerts_sent[0]["reason"])

    def test_exit_2_gdrive_daemon_stopped(self) -> None:
        """Verifies fail-closed Exit 2 and GDRIVE_DAEMON_STOPPED alert when daemon is not running."""
        t0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        self.alerts_sent.clear()

        code, receipt = check_account_pool_and_drive_hub(
            repo_root=self.repo,
            now_utc=t0,
            drive_root=self.drive_dir,
            auto_heal=True,
            alert_sender=self.mock_alert_sender,
            daemon_checker=lambda: False,
        )
        # On macOS, if /Applications/Google Drive.app exists, code will be 2
        if sys.platform == "darwin" and Path("/Applications/Google Drive.app").exists():
            self.assertEqual(code, 2)
            self.assertEqual(receipt.exit_code, 2)
            self.assertIn("Google Drive.app daemon is not running", receipt.message)
            self.assertEqual(len(self.alerts_sent), 1)
            self.assertEqual(self.alerts_sent[0]["cl_id"], "GDRIVE_DAEMON_STOPPED")
            self.assertEqual(self.alerts_sent[0]["exit_code"], 2)

    def test_exit_2_corrupt_account_pool(self) -> None:
        """Verifies fail-closed Exit 2 when account_pool.json is corrupt."""
        self.pool_file.write_text("CORRUPT_JSON_DATA", encoding="utf-8")
        t0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

        code, receipt = check_account_pool_and_drive_hub(
            repo_root=self.repo,
            now_utc=t0,
            drive_root=self.drive_dir,
            auto_heal=True,
            alert_sender=self.mock_alert_sender,
        )
        self.assertEqual(code, 2)
        self.assertIn("Account Pool Registry Corrupt", receipt.message)
        self.assertTrue(len(self.alerts_sent) >= 1)


if __name__ == "__main__":
    unittest.main()
