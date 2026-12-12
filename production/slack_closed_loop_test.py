#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic E2E tests for layered Slack channel routing and closed-loop Dapper + Monarchy thread healing."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from typing import Any, Dict, List, Tuple
import urllib.request

from production.headless_healer import ClosedLoopHealReceipt, execute_closed_loop_heal
from production.metascuba_alert import (
    dispatch_metascuba_alert,
    dispatch_pre_tool_guard_alert,
    resolve_metascuba_channel,
)
from production.remote_trigger_service import route_slack_action
from production.slack_notifier import (
    DEFAULT_SLACK_CHANNEL,
    post_thread_reply,
    resolve_slack_channel,
    resolve_watchdog_channel_id,
    send_slack_alert_with_receipt,
)


class SlackClosedLoopTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.now_utc = datetime(2026, 12, 6, 8, 45, 0, tzinfo=timezone.utc)
        self.state_file = self.root / ".citc" / "metascuba_state.json"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_layered_channel_routing_core_and_services(self) -> None:
        for core_id in (
            "piper",
            "citc",
            "monarchy",
            "presubmit",
            "infra",
            "production",
            "base",
            "util",
            "scripts",
            "control_plane",
        ):
            self.assertEqual(resolve_slack_channel(layer=core_id), "#meta-scuba-ui-watchdog")
            self.assertEqual(resolve_slack_channel(service=core_id), "#meta-scuba-ui-watchdog")
            self.assertEqual(resolve_metascuba_channel(service=core_id), "#meta-scuba-ui-watchdog")

        service_expectations = {
            "botmart": "#botmart",
            "services/botmart": "#botmart",
            "whatsapp-bot": "#whatsapp-bot",
            "whatsapp_bot": "#whatsapp-bot",
            "whatsapp": "#whatsapp-bot",
            "portfolio-pulse": "#portfolio-pulse",
            "portfolio": "#portfolio-pulse",
            "vq-orders-watchdog": "#vq-orders-watchdog",
            "vqlake": "#vq-orders-watchdog",
            "vq_orders": "#vq-orders-watchdog",
            "indiamart-error-report": "#indiamart-error-report",
            "indiamart": "#indiamart-error-report",
            "unknown_billing_cron": "#system-error-alerts",
            "services/some_other_svc": "#system-error-alerts",
        }
        for svc, expected in service_expectations.items():
            self.assertEqual(resolve_slack_channel(service=svc), expected, f"Failed for {svc}")
            self.assertEqual(resolve_metascuba_channel(service=svc), expected, f"Failed MetaScuba for {svc}")

        # Explicit channel override and default preservation
        self.assertEqual(resolve_slack_channel(service="botmart", channel="#override"), "#override")
        self.assertEqual(DEFAULT_SLACK_CHANNEL, "C0CBC1TMQM7")

    def test_metascuba_layered_routing_and_thread_ts_capture(self) -> None:
        posted_payloads: List[Dict[str, Any]] = []

        def mock_transport(req: urllib.request.Request, timeout: float) -> Tuple[int, str]:
            posted_payloads.append(json.loads(req.data.decode("utf-8")))
            return 200, json.dumps({"ok": True, "ts": "1765000100.123456"})

        code, receipt = dispatch_metascuba_alert(
            cl_id="CL_20261206_e414209e",
            service="vqlake",
            exit_code=1,
            reason="Invoice math mismatch",
            now_utc=self.now_utc,
            token="DUMMY_SLACK_TOKEN",
            state_file_path=str(self.state_file),
            transport=mock_transport,
            trace_id="dapper-trace-abc",
            use_layered_routing=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(receipt.channel, "#vq-orders-watchdog")
        self.assertEqual(receipt.thread_ts, "1765000100.123456")
        self.assertEqual(receipt.trace_id, "dapper-trace-abc")
        self.assertEqual(posted_payloads[0]["channel"], "#vq-orders-watchdog")

    def test_closed_loop_heal_success_posts_fixed_verified_to_same_thread_ts(self) -> None:
        slack_calls: List[Dict[str, Any]] = []
        monarchy_cmds: List[List[str]] = []
        captured_trace_payloads: List[Dict[str, Any]] = []

        def mock_slack_transport(req: urllib.request.Request, timeout: float) -> Tuple[int, str]:
            payload = json.loads(req.data.decode("utf-8"))
            slack_calls.append(payload)
            if len(slack_calls) == 1:
                return 200, json.dumps({"ok": True, "ts": "1765000200.000111"})
            return 200, json.dumps({"ok": True, "ts": "1765000205.000222", "thread_ts": payload.get("thread_ts")})

        def mock_monarchy_runner(cmd: List[str], cwd: Path) -> Tuple[int, str, str]:
            monarchy_cmds.append(cmd)
            trace_idx = cmd.index("--trace-file") + 1
            trace_data = json.loads(Path(cmd[trace_idx]).read_text(encoding="utf-8"))
            captured_trace_payloads.append(trace_data)
            return 0, json.dumps({"passed": True, "exit_code": 0}), ""

        def mock_git_diff_runner(cwd: Path) -> Tuple[int, str, str]:
            return 0, "services/botmart/sniper.py | 4 ++--", ""

        receipt: ClosedLoopHealReceipt = execute_closed_loop_heal(
            intent="fix botmart sniper dedup",
            root_cause="Duplicate lead ingestion on retry",
            service="botmart",
            broken_path="services/botmart/sniper.py",
            severity="CRITICAL",
            repo_root=self.root,
            token="DUMMY_SLACK_TOKEN",
            monarchy_runner=mock_monarchy_runner,
            git_diff_runner=mock_git_diff_runner,
            slack_transport=mock_slack_transport,
        )

        self.assertTrue(receipt.success)
        self.assertEqual(receipt.exit_code, 0)
        self.assertEqual(receipt.status, "FIXED_AND_VERIFIED")
        self.assertEqual(receipt.channel, "#botmart")
        self.assertEqual(receipt.thread_ts, "1765000200.000111")
        self.assertTrue(receipt.reply_posted)

        # Verify initial alert has manual 1-Click Auto-Fix button fallback
        self.assertEqual(len(slack_calls), 2)
        initial_blocks_json = json.dumps(slack_calls[0]["blocks"], ensure_ascii=False)
        self.assertIn("🔧 1-Click Auto-Fix & Re-Verify", initial_blocks_json)
        self.assertEqual(slack_calls[0]["channel"], "#botmart")

        # Verify bin/piper monarchy command and Dapper trace propagation
        self.assertEqual(len(monarchy_cmds), 1)
        cmd = monarchy_cmds[0]
        self.assertTrue(cmd[1].endswith("bin/piper"))
        self.assertEqual(cmd[2], "monarchy")
        self.assertIn("--full-presubmit", cmd)
        self.assertIn("--json", cmd)
        self.assertIn("--trace-file", cmd)
        self.assertEqual(captured_trace_payloads[0]["spans"][0]["trace_id"], receipt.trace_id)

        # Verify thread reply goes to EXACT same thread_ts and channel
        reply_payload = slack_calls[1]
        self.assertEqual(reply_payload["channel"], "#botmart")
        self.assertEqual(reply_payload["thread_ts"], "1765000200.000111")
        expected_reply = (
            f"[FIXED & VERIFIED] {receipt.trace_id} | "
            "Duplicate lead ingestion on retry | "
            "services/botmart/sniper.py | 4 ++-- | Exit Code 0"
        )
        self.assertEqual(reply_payload["text"], expected_reply)
        self.assertEqual(receipt.reply_text, expected_reply)

    def test_closed_loop_heal_failure_posts_escalated_to_same_thread_ts(self) -> None:
        slack_calls: List[Dict[str, Any]] = []

        def mock_slack_transport(req: urllib.request.Request, timeout: float) -> Tuple[int, str]:
            payload = json.loads(req.data.decode("utf-8"))
            slack_calls.append(payload)
            if len(slack_calls) == 1:
                return 200, json.dumps({"ok": True, "ts": "1765000300.000999"})
            return 200, json.dumps({"ok": True, "ts": "1765000305.000888", "thread_ts": payload.get("thread_ts")})

        receipt = execute_closed_loop_heal(
            intent="fix piper presubmit cage",
            root_cause="Protected OWNERS mutation required",
            layer="piper",
            severity="WARN",
            repo_root=self.root,
            token="DUMMY_SLACK_TOKEN",
            monarchy_runner=lambda cmd, cwd: (1, "", "guard blocked"),
            git_diff_runner=lambda cwd: (0, "0 files changed", ""),
            slack_transport=mock_slack_transport,
        )

        self.assertFalse(receipt.success)
        self.assertEqual(receipt.exit_code, 1)
        self.assertEqual(receipt.status, "ESCALATED_HUMAN_REQUIRED")
        self.assertEqual(receipt.channel, "#meta-scuba-ui-watchdog")
        self.assertEqual(receipt.thread_ts, "1765000300.000999")
        self.assertTrue(receipt.reply_posted)

        self.assertEqual(len(slack_calls), 2)
        self.assertEqual(slack_calls[1]["channel"], "#meta-scuba-ui-watchdog")
        self.assertEqual(slack_calls[1]["thread_ts"], "1765000300.000999")
        self.assertIn("[ESCALATED - HUMAN INTERVENTION REQUIRED]", slack_calls[1]["text"])
        self.assertIn(receipt.trace_id, slack_calls[1]["text"])
        self.assertIn("Exit Code 1", slack_calls[1]["text"])

    def test_remote_trigger_route_slack_action_closed_loop_thread_reply(self) -> None:
        slack_calls: List[Dict[str, Any]] = []

        def mock_slack_transport(req: urllib.request.Request, timeout: float) -> Tuple[int, str]:
            payload = json.loads(req.data.decode("utf-8"))
            slack_calls.append(payload)
            return 200, json.dumps({"ok": True, "ts": "1765000405.000777", "thread_ts": payload.get("thread_ts")})

        interactive_payload = {
            "token": "DUMMY_SLACK_TOKEN",
            "container": {"message_ts": "1765000400.000555"},
            "actions": [
                {
                    "action_id": "trigger_fde_healer",
                    "value": json.dumps({
                        "action": "heal",
                        "target": "services/whatsapp/worker.py",
                        "service": "whatsapp-bot",
                        "trace_id": "dapper-interactive-777",
                        "root_cause": "Session reconnect loop",
                    }),
                }
            ],
        }

        code, receipt_dict = route_slack_action(
            payload=interactive_payload,
            raw_body=json.dumps(interactive_payload).encode("utf-8"),
            now_utc=self.now_utc,
            repo_root=self.root,
            monarchy_runner=lambda cmd, cwd: (0, json.dumps({"passed": True}), ""),
            git_diff_runner=lambda cwd: (0, "services/whatsapp/worker.py | 2 +-", ""),
            slack_transport=mock_slack_transport,
        )

        self.assertEqual(code, 0)
        self.assertEqual(receipt_dict["status"], "FIXED_AND_VERIFIED")
        self.assertEqual(receipt_dict["channel"], "#whatsapp-bot")
        self.assertEqual(receipt_dict["thread_ts"], "1765000400.000555")
        self.assertEqual(receipt_dict["trace_id"], "dapper-interactive-777")
        self.assertTrue(receipt_dict["reply_posted"])
        self.assertEqual(len(slack_calls), 1)
        self.assertEqual(slack_calls[0]["thread_ts"], "1765000400.000555")
        self.assertEqual(slack_calls[0]["channel"], "#whatsapp-bot")
        self.assertIn("[FIXED & VERIFIED] dapper-interactive-777", slack_calls[0]["text"])

    def test_zero_silent_drop_when_slack_token_missing(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            receipt = send_slack_alert_with_receipt(
                title="No token test",
                message="Testing non-silent failure",
                severity="CRITICAL",
                service="portfolio-pulse",
                token="",
            )
            self.assertFalse(receipt.ok)
            self.assertEqual(receipt.channel, "#portfolio-pulse")
            self.assertEqual(receipt.error, "missing_slack_token")

            reply = post_thread_reply(
                channel="#indiamart-error-report",
                thread_ts="1765000500.000111",
                text="reply",
                token="",
            )
            self.assertFalse(reply.ok)
            self.assertEqual(reply.error, "missing_slack_token")

    def test_pre_tool_guard_spam_cooldown_and_citc_audit_log(self) -> None:
        slack_calls: List[Dict[str, Any]] = []
        audit_log = self.root / ".citc" / "pre_tool_guard_audit.jsonl"

        def mock_sender(**kwargs: Any) -> bool:
            slack_calls.append(kwargs)
            return True

        s1 = dispatch_pre_tool_guard_alert(
            tool_name="read_file",
            deny_reason="Token-bleed guard: use rg -n first.",
            target="PRESUBMIT.py",
            repo_root=self.root,
            now_utc=self.now_utc,
            cooldown_seconds=300,
            state_file_path=str(self.state_file),
            audit_log_path=str(audit_log),
            slack_sender=mock_sender,
        )
        s2 = dispatch_pre_tool_guard_alert(
            tool_name="read_file",
            deny_reason="Token-bleed guard: use rg -n first.",
            target="PRESUBMIT.py",
            repo_root=self.root,
            now_utc=self.now_utc,
            cooldown_seconds=300,
            state_file_path=str(self.state_file),
            audit_log_path=str(audit_log),
            slack_sender=mock_sender,
        )

        self.assertEqual(s1, "SENT")
        self.assertEqual(s2, "COOLDOWN_SUPPRESSED")
        self.assertEqual(len(slack_calls), 1)
        lines = [json.loads(ln) for ln in audit_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["status"], "SENT")
        self.assertEqual(lines[1]["status"], "COOLDOWN_SUPPRESSED")

    def test_channel_not_found_resolves_dynamically_from_repo_config_and_fallback(self) -> None:
        cfg_dir = self.root / ".agents"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "slack_config.json").write_text(
            json.dumps({
                "watchdog_channel_id": "C0CUSTOMWATCH",
                "channel_ids": {"#meta-scuba-ui-watchdog": "C0CUSTOMWATCH"},
            }),
            encoding="utf-8",
        )
        self.assertEqual(resolve_watchdog_channel_id(repo_root=self.root), "C0CUSTOMWATCH")

        attempted_channels: List[str] = []

        def mock_transport(req: urllib.request.Request, timeout: float) -> Tuple[int, str]:
            payload = json.loads(req.data.decode("utf-8"))
            attempted_channels.append(str(payload.get("channel")))
            if payload.get("channel") == "#meta-scuba-ui-watchdog":
                return 200, json.dumps({"ok": False, "error": "channel_not_found"})
            return 200, json.dumps({"ok": True, "ts": "1765000999.000111"})

        receipt = send_slack_alert_with_receipt(
            title="Presubmit Gate Blocked",
            message="Testing channel_not_found recovery",
            severity="CRITICAL",
            channel_id="#meta-scuba-ui-watchdog",
            token="DUMMY_SLACK_TOKEN",
            repo_root=self.root,
            transport=mock_transport,
        )
        self.assertTrue(receipt.ok)
        self.assertEqual(receipt.channel, "C0CUSTOMWATCH")
        self.assertEqual(attempted_channels, ["#meta-scuba-ui-watchdog", "C0CUSTOMWATCH"])

        # Also verify graceful handling when even fallback returns channel_not_found
        def mock_all_missing(req: urllib.request.Request, timeout: float) -> Tuple[int, str]:
            return 200, json.dumps({"ok": False, "error": "channel_not_found"})

        with patch.dict(os.environ, {}, clear=True):
            fail_receipt = send_slack_alert_with_receipt(
                title="Presubmit Gate Blocked",
                message="Testing persistent channel_not_found",
                severity="CRITICAL",
                channel_id="#nonexistent-channel",
                token="DUMMY_SLACK_TOKEN",
                transport=mock_all_missing,
            )
        self.assertFalse(fail_receipt.ok)
        self.assertEqual(fail_receipt.error, "channel_not_found")


if __name__ == "__main__":
    unittest.main()
