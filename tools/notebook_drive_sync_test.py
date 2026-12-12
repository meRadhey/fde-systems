#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic Boundary Unit Tests for tools.notebook_drive_sync.

Verifies:
- Exit 0: Deterministic generation + atomic mirror across all services + control_plane.
- Exit 1: Stale/drift detection when runbooks or Drive mirrors deviate.
- Exit 2: Missing Google Drive root fail-closed under --require-drive.
- Deterministic UTC/IST injection and atomic fsync write safety.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from production.metascuba_alert import MetaScubaAlertReceipt
from tools.notebook_drive_sync import (
    compute_sha256,
    generate_runbook_content,
    is_gdrive_daemon_running,
    list_all_targets,
    main,
    mirror_to_drive,
    sync_service_runbook,
    check_drift,
    find_default_drive_root,
)


class TestNotebookDriveSync(unittest.TestCase):
    """Hermetic unit tests for Universal Master Runbook & Google Drive Mirror."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.test_dir.name) / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)

        self.drive_dir = Path(self.test_dir.name) / "drive"
        self.drive_dir.mkdir(parents=True, exist_ok=True)

        # Create minimal repo structure
        (self.repo / "g3doc").mkdir(parents=True, exist_ok=True)
        (self.repo / "g3doc" / "BUILD.bazel").write_text(
            'package(default_visibility = ["//visibility:public"])\n\nexports_files([\n    "index.md",\n])\n',
            encoding="utf-8",
        )
        (self.repo / "g3doc" / "index.md").write_text(
            "# System Documentation\n\n[index.md](index.md)\n",
            encoding="utf-8",
        )
        (self.repo / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")

        # Create all 5 canonical services
        services = ["vqlake", "botmart", "portfolio", "idfc_dispute", "life_ops"]
        for svc in services:
            svc_dir = self.repo / "services" / svc
            svc_dir.mkdir(parents=True, exist_ok=True)
            (svc_dir / "BUILD.bazel").write_text('package(default_visibility = ["//visibility:private"])\n', encoding="utf-8")
            (svc_dir / "OWNERS").write_text(f"{svc}-sre@google.com\n", encoding="utf-8")
            (svc_dir / "CONTEXT.md").write_text(f"# Canonical {svc}\n\nPrimary mission of {svc}.\n", encoding="utf-8")
            slo_dict = {
                "service": svc,
                "version": "1.0.0",
                "archetype": "C: Transactional Core" if svc in ("portfolio", "idfc_dispute") else "B: Signal/Pattern Engine",
                "slo_targets": [
                    {
                        "name": "availability",
                        "metric": f"{svc}_availability",
                        "target_percent": 99.9,
                        "window_days": 30,
                        "description": f"Availability for {svc}.",
                    }
                ],
            }
            (svc_dir / "slo.json").write_text(json.dumps(slo_dict, indent=2), encoding="utf-8")

        self.now_utc = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def test_exit_0_deterministic_generation_and_mirror_all_targets(self) -> None:
        """Verify Exit 0: all 5 services + control_plane stamped and mirrored to Drive."""
        targets = list_all_targets(self.repo)
        self.assertEqual(len(targets), 6)
        self.assertIn("control_plane", targets)
        self.assertIn("life_ops", targets)
        self.assertIn("vqlake", targets)
        self.assertIn("botmart", targets)
        self.assertIn("portfolio", targets)
        self.assertIn("idfc_dispute", targets)

        # Run CLI with --all and injectable drive-root
        exit_code = main([
            "--all",
            "--repo-root", str(self.repo),
            "--drive-root", str(self.drive_dir),
            "--require-drive",
        ])
        self.assertEqual(exit_code, 0)

        # Assert all local g3doc runbooks exist and are stamped
        for t in targets:
            local_rb = self.repo / "g3doc" / f"{t}_master_runbook_sre_architecture.md"
            self.assertTrue(local_rb.is_file(), f"Missing local runbook for {t}")

            local_text = local_rb.read_text(encoding="utf-8")
            self.assertIn("<!-- NOTEBOOK_DRIVE_SYNC_START -->", local_text)
            self.assertIn("<!-- NOTEBOOK_DRIVE_SYNC_END -->", local_text)
            self.assertIn("Live Master SHA:", local_text)

            # Assert Google Drive mirror exists and matches exact SHA-256 for both .md and .txt
            drive_rb_md = self.drive_dir / "FDE-Systems" / t / f"{t}_master_runbook_sre_architecture.md"
            drive_rb_txt = self.drive_dir / "FDE-Systems" / t / f"{t}_master_runbook_sre_architecture.txt"
            self.assertTrue(drive_rb_md.is_file(), f"Missing Drive .md mirror for {t} at {drive_rb_md}")
            self.assertTrue(drive_rb_txt.is_file(), f"Missing Drive .txt mirror for {t} at {drive_rb_txt}")

            local_sha = compute_sha256(local_rb.read_bytes())
            drive_sha_md = compute_sha256(drive_rb_md.read_bytes())
            drive_sha_txt = compute_sha256(drive_rb_txt.read_bytes())
            self.assertEqual(local_sha, drive_sha_md, f".md SHA mismatch for {t}")
            self.assertEqual(local_sha, drive_sha_txt, f".txt SHA mismatch for {t}")

        # Assert g3doc/BUILD.bazel exports all runbooks
        g3doc_build = (self.repo / "g3doc" / "BUILD.bazel").read_text(encoding="utf-8")
        for t in targets:
            self.assertIn(f"{t}_master_runbook_sre_architecture.md", g3doc_build)

        # Assert g3doc/index.md links all runbooks
        g3doc_index = (self.repo / "g3doc" / "index.md").read_text(encoding="utf-8")
        for t in targets:
            self.assertIn(f"{t}_master_runbook_sre_architecture.md", g3doc_index)

    def test_exit_1_stale_drift_detection(self) -> None:
        """Verify Exit 1: Stale/drift detection triggered when content deviates (.md or .txt)."""
        # 1. First sync to establish clean baseline
        sync_service_runbook("vqlake", repo_root=self.repo, drive_root=self.drive_dir, require_drive=True)

        # Check drift on clean state
        is_drifted, msgs = check_drift(["vqlake"], repo_root=self.repo, drive_root=self.drive_dir)
        self.assertFalse(is_drifted)
        self.assertEqual(len(msgs), 0)

        # 2. Tamper with Drive .md mirror content to simulate drift
        drive_file_md = self.drive_dir / "FDE-Systems" / "vqlake" / "vqlake_master_runbook_sre_architecture.md"
        drive_file_md.write_text("TAMPERED_CONTENT_UNAUTHORIZED_MUTATION", encoding="utf-8")

        # Check drift again -> must detect drift in .md
        is_drifted, msgs = check_drift(["vqlake"], repo_root=self.repo, drive_root=self.drive_dir)
        self.assertTrue(is_drifted)
        self.assertTrue(any("CONTENT_DRIFT" in m and "Drive .md" in m for m in msgs))

        # CLI must return Exit 1 under --check
        exit_code = main([
            "--service", "vqlake",
            "--check",
            "--repo-root", str(self.repo),
            "--drive-root", str(self.drive_dir),
        ])
        self.assertEqual(exit_code, 1)

        # Re-sync to restore clean state
        sync_service_runbook("vqlake", repo_root=self.repo, drive_root=self.drive_dir, require_drive=True)

        # 3. Tamper with Drive .txt mirror content to simulate drift
        drive_file_txt = self.drive_dir / "FDE-Systems" / "vqlake" / "vqlake_master_runbook_sre_architecture.txt"
        drive_file_txt.write_text("TAMPERED_TXT_CONTENT_UNAUTHORIZED_MUTATION", encoding="utf-8")

        # Check drift again -> must detect drift in .txt
        is_drifted, msgs = check_drift(["vqlake"], repo_root=self.repo, drive_root=self.drive_dir)
        self.assertTrue(is_drifted)
        self.assertTrue(any("CONTENT_DRIFT" in m and "Drive .txt" in m for m in msgs))

        # CLI must return Exit 1 under --check
        exit_code = main([
            "--service", "vqlake",
            "--check",
            "--repo-root", str(self.repo),
            "--drive-root", str(self.drive_dir),
        ])
        self.assertEqual(exit_code, 1)

    def test_exit_2_missing_drive_root_fail_closed(self) -> None:
        """Verify Exit 2: Missing Drive root fails closed when --require-drive is passed."""
        non_existent_drive = self.repo / "nonexistent_cloud_mount"

        exit_code = main([
            "--service", "portfolio",
            "--repo-root", str(self.repo),
            "--drive-root", str(non_existent_drive),
            "--require-drive",
        ])
        self.assertEqual(exit_code, 2)

    def test_now_utc_deterministic_injection(self) -> None:
        """Verify deterministic injection of now_utc produces exact repeatable headers."""
        fixed_time = datetime(2026, 11, 29, 14, 30, 0, tzinfo=timezone.utc)
        content_1, sha_1 = generate_runbook_content("botmart", self.repo, now_utc=fixed_time)
        content_2, sha_2 = generate_runbook_content("botmart", self.repo, now_utc=fixed_time)

        self.assertEqual(content_1, content_2)
        self.assertEqual(sha_1, sha_2)
        self.assertIn("2026-11-29T14:30:00Z", content_1)
        self.assertIn("2026-11-29 20:00:00 IST", content_1)

    def test_service_onboarding_generates_and_mirrors_runbook(self) -> None:
        """Verify tools.service_onboard automatically triggers runbook generation & mirror."""
        from tools.service_onboard import main as service_onboard_main

        # Emulate environment drive root
        os.environ["GOOGLE_DRIVE_ROOT"] = str(self.drive_dir)
        try:
            exit_code = service_onboard_main([
                "telemetry_stream",
                "--repo-root", str(self.repo),
                "--archetype", "ARCHETYPE_A_DATA_FUNNEL",
            ])
            self.assertEqual(exit_code, 0)

            # Check that runbook was automatically created
            rb_path = self.repo / "g3doc" / "telemetry_stream_master_runbook_sre_architecture.md"
            self.assertTrue(rb_path.is_file())

            # Check Drive mirror was created
            drive_rb = self.drive_dir / "FDE-Systems" / "telemetry_stream" / "telemetry_stream_master_runbook_sre_architecture.md"
            self.assertTrue(drive_rb.is_file())
        finally:
            os.environ.pop("GOOGLE_DRIVE_ROOT", None)


    def test_single_primary_drive_hub_lock_and_metascuba_alert(self) -> None:
        """Verifies single primary Drive hub sync, MetaScuba alert on sha256 update, and offline Exit 2."""
        alerts: list[dict] = []

        def mock_alert_sender(**kwargs):
            alerts.append(kwargs)
            receipt = MetaScubaAlertReceipt(
                cl_id=kwargs.get("cl_id", "TEST_CL"),
                service="tools",
                exit_code=kwargs.get("exit_code", 0),
                channel=kwargs.get("channel") or "C0SYNCTEST",
                bot_name="MetaScuba",
                timestamp_utc=kwargs["now_utc"].isoformat(),
                status="SENT",
                dedup_key="test_key",
                reason=kwargs.get("reason", ""),
                http_status=200,
            )
            return 0, receipt

        # 1. Sync vqlake to valid drive_dir -> Exit 0 and sends MetaScuba alert
        t0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        receipt0 = sync_service_runbook(
            "vqlake",
            repo_root=self.repo,
            drive_root=self.drive_dir,
            now_utc=t0,
            require_drive=True,
            primary_drive_email="hub@google.com",
            alert_sender=mock_alert_sender,
        )
        self.assertEqual(receipt0.exit_code, 0)
        self.assertTrue(len(alerts) >= 1)
        self.assertIn("Drive Hub Synced", alerts[-1]["reason"])
        self.assertIn("vqlake_master_runbook_sre_architecture.md", alerts[-1]["reason"])

        # 2. Sync to offline drive -> Exit 2 fail-closed and sends offline MetaScuba alert
        offline_drive = self.repo / "offline_drive_mount_nonexistent"
        alerts.clear()
        receipt2 = sync_service_runbook(
            "vqlake",
            repo_root=self.repo,
            drive_root=offline_drive,
            now_utc=t0,
            require_drive=True,
            primary_drive_email="hub@google.com",
            alert_sender=mock_alert_sender,
            daemon_checker=lambda: True,
        )
        self.assertEqual(receipt2.exit_code, 2)
        self.assertEqual(len(alerts), 1)
        self.assertIn("Drive Hub Offline Fail-Closed", alerts[0]["reason"])

    def test_gdrive_daemon_stopped_fails_closed_exit_2(self) -> None:
        """Verifies that stopped Google Drive daemon with --require-drive triggers Exit 2 and GDRIVE_DAEMON_STOPPED alert."""
        alerts: list[dict] = []

        def mock_alert_sender(**kwargs):
            alerts.append(kwargs)
            receipt = MetaScubaAlertReceipt(
                cl_id=kwargs.get("cl_id", "TEST_CL"),
                service="tools",
                exit_code=kwargs.get("exit_code", 0),
                channel=kwargs.get("channel") or "C0SYNCTEST",
                bot_name="MetaScuba",
                timestamp_utc=kwargs["now_utc"].isoformat(),
                status="SENT",
                dedup_key="test_key",
                reason=kwargs.get("reason", ""),
                http_status=200,
            )
            return 0, receipt

        t0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        # Force daemon_checker to return False (simulating Google Drive stopped)
        receipt = sync_service_runbook(
            "vqlake",
            repo_root=self.repo,
            drive_root=self.drive_dir,
            now_utc=t0,
            require_drive=True,
            primary_drive_email="hub@google.com",
            alert_sender=mock_alert_sender,
            daemon_checker=lambda: False,
        )
        self.assertEqual(receipt.exit_code, 2)
        self.assertEqual(receipt.status, "FAIL_CLOSED")
        self.assertIn("daemon is not running", receipt.message)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["cl_id"], "GDRIVE_DAEMON_STOPPED")
        self.assertEqual(alerts[0]["exit_code"], 2)
        self.assertIn("Drive Daemon Offline", alerts[0]["reason"])

    def test_is_gdrive_daemon_running_hermetic(self) -> None:
        """Verifies is_gdrive_daemon_running uses proc_runner hermetically."""
        import subprocess

        def dummy_runner_success(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="12345\n", stderr="")

        def dummy_runner_fail(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="")

        self.assertTrue(is_gdrive_daemon_running(proc_runner=dummy_runner_success))
        self.assertFalse(is_gdrive_daemon_running(proc_runner=dummy_runner_fail))

    def test_slack_routing_config_resolution_and_fail_closed_exit_2(self) -> None:
        """Verifies dynamic Slack routing config resolution and Exit 2 on corrupt/missing-required config."""
        from unittest.mock import patch
        from tools.notebook_drive_sync import resolve_sync_slack_channel

        agents_dir = self.repo / ".agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        (agents_dir / "slack_config.json").write_text(
            json.dumps({"channel_ids": {"notebook_drive_sync": "C0SYNCHUB1"}}),
            encoding="utf-8",
        )
        alerts: list[dict] = []

        def mock_alert_sender(**kwargs):
            alerts.append(kwargs)
            return 0, MetaScubaAlertReceipt(
                cl_id=kwargs.get("cl_id", "TEST_CL"),
                service="tools",
                exit_code=kwargs.get("exit_code", 0),
                channel=kwargs.get("channel") or "C0SYNCHUB1",
                bot_name="MetaScuba",
                timestamp_utc=kwargs["now_utc"].isoformat(),
                status="SENT",
                dedup_key="test_key",
                reason=kwargs.get("reason", ""),
                http_status=200,
            )

        t0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        receipt_ok = sync_service_runbook(
            "vqlake",
            repo_root=self.repo,
            drive_root=self.drive_dir,
            now_utc=t0,
            require_drive=True,
            primary_drive_email="hub@google.com",
            alert_sender=mock_alert_sender,
        )
        self.assertEqual(receipt_ok.exit_code, 0)
        self.assertEqual(alerts[-1]["channel"], "C0SYNCHUB1")

        # Corrupt JSON routing config fails closed with Exit 2
        (agents_dir / "slack_config.json").write_text("{broken_json", encoding="utf-8")
        receipt_corrupt = sync_service_runbook(
            "vqlake",
            repo_root=self.repo,
            drive_root=self.drive_dir,
            now_utc=t0,
            alert_sender=mock_alert_sender,
        )
        self.assertEqual(receipt_corrupt.exit_code, 2)
        self.assertEqual(receipt_corrupt.status, "FAIL_CLOSED")
        self.assertIn("INVALID_SLACK_ROUTING_CONFIG", receipt_corrupt.message)

        # Missing routing config when require_routing_config=True fails closed with Exit 2
        (agents_dir / "slack_config.json").unlink()
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("net.slack_routing.get_secret", return_value=""),
        ):
            with self.assertRaises(ValueError):
                resolve_sync_slack_channel(repo_root=self.repo, strict=True)
            rc_missing = main([
                "--service", "vqlake",
                "--repo-root", str(self.repo),
                "--require-routing-config",
                "--json",
            ])
            self.assertEqual(rc_missing, 2)

        # Invalid service name fails closed with Exit 2
        rc_invalid_svc = main([
            "--service", "../escape",
            "--repo-root", str(self.repo),
            "--json",
        ])
        self.assertEqual(rc_invalid_svc, 2)


if __name__ == "__main__":
    unittest.main()
