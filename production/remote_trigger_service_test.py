#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic boundary tests for Pipe 3 Slack HMAC Bridge & Pipe 1 LaunchD Manager.

Validates Google SRE Canonical Invariants (--disable-socket safe):
1. Valid Slack HMAC + timestamp + confirm_mark_paid / slay_boss_mark_paid -> Exit 0.
2. Forged X-Slack-Signature or replayed timestamp (> 300s) or Maker == Checker -> Exit 1.
3. Missing SLACK_SIGNING_SECRET or corrupt JSON/plist -> Exit 2 (fail-closed).
4. LaunchD manager validation and atomic plist deployment.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import plistlib
import tempfile
import unittest

from production.launchd_manager import (
    atomic_install_plist,
    load_port_registry,
    validate_plist,
)
from production.remote_trigger_service import (
    compute_slack_signature,
    main as remote_trigger_main,
    parse_slack_payload,
    route_slack_action,
    verify_slack_hmac,
)


class RemoteTriggerServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.now_utc = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        self.ts_str = str(int(self.now_utc.timestamp()))
        self.secret = "test-sre-signing-secret-pipe3"
        self.valid_body = b'{"action": "confirm_mark_paid", "maker": "engine@local", "checker": "approver@local", "item_id": "rent_nov2026"}'
        self.temp_dir = tempfile.mkdtemp(prefix="fde_remote_trigger_test_")
        self.root = Path(self.temp_dir)

    def test_valid_slack_hmac_and_dual_custody_exit_0(self) -> None:
        """Valve 1: Valid Slack HMAC + timestamp + confirm_mark_paid with distinct Maker/Checker -> Exit 0."""
        sig = compute_slack_signature(self.valid_body, self.ts_str, self.secret)
        code, msg = verify_slack_hmac(
            raw_body=self.valid_body,
            timestamp_header=self.ts_str,
            signature_header=sig,
            signing_secret=self.secret,
            now_utc=self.now_utc,
        )
        self.assertEqual(code, 0)
        self.assertIn("verified successfully", msg)

        # Route action through tool_proxy
        payload = parse_slack_payload(self.valid_body)
        action_code, receipt = route_slack_action(
            payload=payload,
            raw_body=self.valid_body,
            now_utc=self.now_utc,
            repo_root=self.root,
        )
        self.assertEqual(action_code, 0)
        self.assertEqual(receipt.get("status"), "ADMITTED")
        self.assertEqual(receipt.get("exit_code"), 0)
        self.assertIsNotNone(receipt.get("signature"))

    def test_forged_slack_signature_exit_1(self) -> None:
        """Valve 2: Forged signature -> Exit 1 (HTTP 401/403)."""
        forged_sig = "v0=0000000000000000000000000000000000000000000000000000000000000000"
        code, msg = verify_slack_hmac(
            raw_body=self.valid_body,
            timestamp_header=self.ts_str,
            signature_header=forged_sig,
            signing_secret=self.secret,
            now_utc=self.now_utc,
        )
        self.assertEqual(code, 1)
        self.assertIn("Forged or invalid X-Slack-Signature", msg)

    def test_replayed_timestamp_skew_exit_1(self) -> None:
        """Valve 3: Replayed timestamp (>300s skew) -> Exit 1."""
        stale_ts = str(int(self.now_utc.timestamp()) - 305)
        sig = compute_slack_signature(self.valid_body, stale_ts, self.secret)
        code, msg = verify_slack_hmac(
            raw_body=self.valid_body,
            timestamp_header=stale_ts,
            signature_header=sig,
            signing_secret=self.secret,
            now_utc=self.now_utc,
        )
        self.assertEqual(code, 1)
        self.assertIn("exceeds tolerance", msg)

    def test_maker_equals_checker_breach_exit_1(self) -> None:
        """Valve 4: Maker == Checker breach -> Exit 1 (Single-Person rule violation)."""
        breach_body = b'{"action": "confirm_mark_paid", "maker": "tuli@local", "checker": "tuli@local", "item_id": "loan_emi"}'
        sig = compute_slack_signature(breach_body, self.ts_str, self.secret)
        code, _ = verify_slack_hmac(breach_body, self.ts_str, sig, self.secret, self.now_utc)
        self.assertEqual(code, 0)

        payload = parse_slack_payload(breach_body)
        action_code, receipt = route_slack_action(
            payload=payload,
            raw_body=breach_body,
            now_utc=self.now_utc,
            repo_root=self.root,
        )
        self.assertEqual(action_code, 1)
        self.assertEqual(receipt.get("status"), "DENIED")
        self.assertIn("MPA Violation (Single-Person Rule Breach)", receipt.get("error", ""))

    def test_missing_signing_secret_fail_closed_exit_2(self) -> None:
        """Valve 5: Missing SLACK_SIGNING_SECRET -> Exit 2 (Fail-Closed)."""
        code, msg = verify_slack_hmac(
            raw_body=self.valid_body,
            timestamp_header=self.ts_str,
            signature_header="v0=anysig",
            signing_secret="",
            now_utc=self.now_utc,
        )
        self.assertEqual(code, 2)
        self.assertIn("Missing SLACK_SIGNING_SECRET (fail-closed invariant breach)", msg)

    def test_corrupt_payload_json_exit_2(self) -> None:
        """Valve 6: Corrupt payload JSON in CLI verification -> Exit 2."""
        ret = remote_trigger_main([
            "--verify-hmac",
            "--body", "{not-valid-json",
            "--timestamp", self.ts_str,
            "--secret", self.secret,
            "--signature", compute_slack_signature(b"{not-valid-json", self.ts_str, self.secret),
            "--action-payload", "{corrupt: true",
            "--now", self.now_utc.isoformat(),
        ])
        self.assertEqual(ret, 2)

    def test_tailscale_healthcheck_routing_exit_0(self) -> None:
        """Valve 7: Tailscale failover/healthcheck routing -> Exit 0."""
        payload = {"action": "tailscale_healthcheck"}
        code, receipt = route_slack_action(payload, b"{}", self.now_utc, repo_root=self.root)
        self.assertEqual(code, 0)
        self.assertEqual(receipt.get("status"), "ADMITTED")
        self.assertIn("mesh", receipt)

    def test_self_test_cli_exit_0(self) -> None:
        """Valve 8: Hermetic self-test CLI runs without socket -> Exit 0."""
        ret = remote_trigger_main(["--self-test", "--repo-root", str(self.root)])
        self.assertEqual(ret, 0)


class LaunchDManagerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp(prefix="fde_launchd_test_")
        self.target_dir = Path(self.temp_dir)

    def test_validate_and_install_pulse_and_remote_trigger_plists(self) -> None:
        """Asserts valid XML (plistlib.loads) and atomic installation for Pipe 1 & Pipe 3 plists."""
        repo_root = Path(__file__).resolve().parent.parent
        pulse_plist = repo_root / "production/com.fde.life_ops.pulse.plist"
        trigger_plist = repo_root / "production/com.fde.remote_trigger.plist"

        # Validate syntax
        d1 = validate_plist(pulse_plist)
        self.assertEqual(d1.get("Label"), "com.fde.life_ops.pulse")
        self.assertEqual(d1.get("WatchPaths"), ["$HOME/Library/Messages/chat.db"])
        self.assertEqual(d1.get("StartCalendarInterval"), {"Hour": 8, "Minute": 30})

        d2 = validate_plist(trigger_plist)
        self.assertEqual(d2.get("Label"), "com.fde.remote_trigger")
        self.assertTrue(d2.get("RunAtLoad"))
        self.assertTrue(d2.get("KeepAlive"))

        # Atomic installation into temp target dir
        installed1 = atomic_install_plist(pulse_plist, dest_dir=self.target_dir)
        self.assertTrue(installed1.is_file())
        self.assertEqual(plistlib.loads(installed1.read_bytes())["Label"], "com.fde.life_ops.pulse")

        installed2 = atomic_install_plist(trigger_plist, dest_dir=self.target_dir)
        self.assertTrue(installed2.is_file())
        self.assertEqual(plistlib.loads(installed2.read_bytes())["Label"], "com.fde.remote_trigger")

    def test_port_registry_contains_port_9230(self) -> None:
        """Asserts Port 9230 is registered in production/port_registry.json."""
        repo_root = Path(__file__).resolve().parent.parent
        reg_file = repo_root / "production/port_registry.json"
        reg = load_port_registry(str(reg_file))
        self.assertIn("9230", reg.get("ports", {}))
        entry = reg["ports"]["9230"]
        self.assertEqual(entry["service"], "remote_trigger_service")


if __name__ == "__main__":
    unittest.main()
