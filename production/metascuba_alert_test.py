# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for production.metascuba_alert: Dedicated MetaScuba SRE Alert Dispatcher."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

from production.metascuba_alert import (
    DEFAULT_METASCUBA_CHANNEL,
    DEFAULT_BOT_NAME,
    build_metascuba_payload,
    compute_dedup_key,
    dispatch_metascuba_alert,
    main,
)


class MetaScubaAlertTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_file = Path(self.temp_dir.name) / "metascuba_state.json"
        self.now_utc = datetime(2026, 11, 28, 9, 20, 0, tzinfo=timezone.utc)
        self.env_patcher = patch.dict(
            os.environ,
            {
                "METASCUBA_SLACK_BOT_TOKEN": "DUMMY_SLACK_TOKEN",
                "METASCUBA_SLACK_CHANNEL": DEFAULT_METASCUBA_CHANNEL,
            },
            clear=True,
        )
        self.env_patcher.start()

    def tearDown(self) -> None:
        self.env_patcher.stop()
        self.temp_dir.cleanup()

    def test_dedup_key_is_deterministic(self) -> None:
        key1 = compute_dedup_key("production", "CL_01", 1, "Budget breach")
        key2 = compute_dedup_key("production", "CL_01", 1, "Budget breach")
        key3 = compute_dedup_key("production", "CL_01", 1, "Different reason")
        self.assertEqual(key1, key2)
        self.assertNotEqual(key1, key3)
        self.assertTrue(key1.startswith("production:CL_01:1:"))

    def test_payload_builder_contains_metascuba_blocks(self) -> None:
        payload = build_metascuba_payload(
            cl_id="CL_20261128_00000002",
            service="production",
            exit_code=1,
            reason="SLO error budget 1h burn rate 15.0x breached",
            now_utc=self.now_utc,
            channel="#metascuba-sre-alerts",
            blocking_violations=["Tier 1 burn rate breached"],
            broken_path="production/error_budget.py",
        )
        self.assertEqual(payload["channel"], "#metascuba-sre-alerts")
        self.assertEqual(payload["username"], "MetaScuba")
        blocks = payload["blocks"]
        self.assertTrue(any("MetaScuba" in b.get("text", {}).get("text", "") for b in blocks))
        self.assertTrue(any("production/error_budget.py" in str(b) for b in blocks))
        self.assertTrue(any("Tier 1 burn rate breached" in str(b) for b in blocks))

    @patch("urllib.request.urlopen")
    def test_successful_dispatch_returns_exit_0(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.getcode.return_value = 200
        mock_resp.read.return_value = json.dumps({"ok": True}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        code, receipt = dispatch_metascuba_alert(
            cl_id="CL_01",
            service="production",
            exit_code=1,
            reason="Burn rate breach",
            now_utc=self.now_utc,
            channel="#metascuba-sre-alerts",
            state_file_path=str(self.state_file),
            preserve_exit_code=False,
        )

        self.assertEqual(code, 0)
        self.assertEqual(receipt.status, "SENT")
        self.assertEqual(receipt.bot_name, "MetaScuba")
        self.assertEqual(receipt.channel, "#metascuba-sre-alerts")

    @patch("urllib.request.urlopen")
    def test_preserve_exit_code_returns_exit_1_on_breach(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.getcode.return_value = 200
        mock_resp.read.return_value = json.dumps({"ok": True}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        code, receipt = dispatch_metascuba_alert(
            cl_id="CL_01",
            service="production",
            exit_code=1,
            reason="Burn rate breach",
            now_utc=self.now_utc,
            channel="#metascuba-sre-alerts",
            state_file_path=str(self.state_file),
            preserve_exit_code=True,
        )

        self.assertEqual(code, 1)
        self.assertEqual(receipt.status, "SENT")

    @patch("urllib.request.urlopen")
    def test_cooldown_suppression_window(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.getcode.return_value = 200
        mock_resp.read.return_value = json.dumps({"ok": True}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        # First alert: sent
        code1, rec1 = dispatch_metascuba_alert(
            cl_id="CL_01",
            service="production",
            exit_code=1,
            reason="Burn rate breach",
            now_utc=self.now_utc,
            cooldown_seconds=300,
            state_file_path=str(self.state_file),
        )
        self.assertEqual(code1, 0)
        self.assertEqual(rec1.status, "SENT")

        # Second alert within 300s: suppressed
        second_time = datetime(2026, 11, 28, 9, 22, 0, tzinfo=timezone.utc)  # +120s
        code2, rec2 = dispatch_metascuba_alert(
            cl_id="CL_01",
            service="production",
            exit_code=1,
            reason="Burn rate breach",
            now_utc=second_time,
            cooldown_seconds=300,
            state_file_path=str(self.state_file),
        )
        self.assertEqual(code2, 0)
        self.assertEqual(rec2.status, "COOLDOWN_SUPPRESSED")
        # Urlopen only called once
        self.assertEqual(mock_urlopen.call_count, 1)

    def test_missing_credentials_fails_closed_exit_2(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            code, receipt = dispatch_metascuba_alert(
                cl_id="CL_01",
                service="production",
                exit_code=1,
                reason="Breach",
                now_utc=self.now_utc,
                token=None,
                webhook_url=None,
                state_file_path=str(self.state_file),
            )
            self.assertEqual(code, 2)
            self.assertEqual(receipt.status, "FAILED")
            self.assertIn("Missing Slack credentials", receipt.error_message or "")

    @patch("urllib.request.urlopen")
    def test_slack_http_error_fails_closed_exit_2(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://slack.com/api/chat.postMessage",
            code=500,
            msg="Internal Server Error",
            hdrs={},  # type: ignore
            fp=None,
        )

        code, receipt = dispatch_metascuba_alert(
            cl_id="CL_01",
            service="production",
            exit_code=1,
            reason="Breach",
            now_utc=self.now_utc,
            state_file_path=str(self.state_file),
        )
        self.assertEqual(code, 2)
        self.assertEqual(receipt.status, "FAILED")
        self.assertIn("500", receipt.error_message or "")

    @patch("urllib.request.urlopen")
    def test_slack_api_not_ok_fails_closed_exit_2(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.getcode.return_value = 200
        mock_resp.read.return_value = json.dumps({"ok": False, "error": "channel_not_found"}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        code, receipt = dispatch_metascuba_alert(
            cl_id="CL_01",
            service="production",
            exit_code=1,
            reason="Breach",
            now_utc=self.now_utc,
            state_file_path=str(self.state_file),
        )
        self.assertEqual(code, 2)
        self.assertEqual(receipt.status, "FAILED")
        self.assertIn("channel_not_found", receipt.error_message or "")

    @patch("urllib.request.urlopen")
    def test_cli_main_execution(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.getcode.return_value = 200
        mock_resp.read.return_value = json.dumps({"ok": True}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        exit_code = main([
            "--cl-id", "CL_CLI_TEST",
            "--service", "production",
            "--exit-code", "1",
            "--reason", "CLI Invocation Test",
            "--channel", "#metascuba-sre-alerts",
            "--state-file", str(self.state_file),
            "--preserve-exit-code",
            "--json",
        ])
        self.assertEqual(exit_code, 1)

    def test_invalid_session_title_returns_exit_1(self) -> None:
        """Non-conforming session title triggers policy violation Exit 1."""
        code, receipt = dispatch_metascuba_alert(
            cl_id="CL_01",
            service="production",
            exit_code=1,
            reason="Breach",
            now_utc=self.now_utc,
            session_title="Generic Untitled Session",
            state_file_path=str(self.state_file),
        )
        self.assertEqual(code, 1)
        self.assertEqual(receipt.status, "FAILED")
        self.assertIn("Non-conforming session title", receipt.error_message or "")

    def test_canonical_session_title_allowed(self) -> None:
        """Valid canonical session title passes validation."""
        mock_transport = MagicMock(return_value=(200, json.dumps({"ok": True})))
        code, receipt = dispatch_metascuba_alert(
            cl_id="CL_20261128_00000011",
            service="production",
            exit_code=1,
            reason="Breach",
            now_utc=self.now_utc,
            session_title="[production] CL_20261128_00000011 :: HARDEN: session-cid-prompt-isolation-and-metascuba-alert",
            state_file_path=str(self.state_file),
            transport=mock_transport,
        )
        self.assertEqual(code, 0)
        self.assertEqual(receipt.status, "SENT")
        self.assertEqual(receipt.session_title, "[production] CL_20261128_00000011 :: HARDEN: session-cid-prompt-isolation-and-metascuba-alert")

    def test_injectable_transport_network_free(self) -> None:
        """Transport injection allows 100% hermetic network-free unit testing."""
        calls = []

        def mock_transport(req: urllib.request.Request, timeout: float) -> tuple[int, str]:
            calls.append((req.full_url, req.data, timeout))
            return 200, json.dumps({"ok": True})

        code, receipt = dispatch_metascuba_alert(
            cl_id="CL_01",
            service="production",
            exit_code=1,
            reason="Transport test",
            now_utc=self.now_utc,
            state_file_path=str(self.state_file),
            transport=mock_transport,
        )
        self.assertEqual(code, 0)
        self.assertEqual(receipt.status, "SENT")
        self.assertEqual(len(calls), 1)

    def test_poison_pill_cooldown_state_recovery(self) -> None:
        """Corrupt JSON in cooldown state file triggers quarantine-reset and recovers cleanly."""
        self.state_file.write_text("{corrupt poison pill json!!", encoding="utf-8")
        code, receipt = dispatch_metascuba_alert(
            cl_id="CL_01",
            service="production",
            exit_code=1,
            reason="Poison pill test",
            now_utc=self.now_utc,
            state_file_path=str(self.state_file),
            transport=lambda req, t: (200, json.dumps({"ok": True})),
        )
        self.assertEqual(code, 0)
        self.assertEqual(receipt.status, "SENT")


if __name__ == "__main__":
    unittest.main()
