#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic Boundary Unit Tests for tools.account_pool.

Verifies:
1. 4-account rotation lifecycle:
   - acct_1 exhaust -> 5h cooldown -> recommends acct_2 + sends MetaScuba Slack alert (Exit 1).
   - acct_2 activate (Exit 0).
   - auto-recovery after now_utc + 5h01m (Exit 0).
2. All 4 accounts exhausted -> reports exact earliest reset timestamp in IST (Exit 1).
3. Corrupt JSON / missing registry -> fail-closed Exit 2.
4. Deterministic --now injection and --disable-socket hermetic safety.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest

from unittest.mock import patch

from production.metascuba_alert import MetaScubaAlertReceipt
from tools.account_pool import (
    AccountProfile,
    get_default_state_file,
    load_pool_state,
    main,
    pool_activate,
    pool_exhaust,
    pool_status,
    resolve_account_pool_channel,
    save_pool_state,
)


class TestAccountPool(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.state_file = Path(self.tmp_dir.name) / "account_pool.json"
        self.alerts_sent: list[dict] = []

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def mock_alert_sender(self, **kwargs) -> tuple[int, MetaScubaAlertReceipt]:
        self.alerts_sent.append(kwargs)
        receipt = MetaScubaAlertReceipt(
            cl_id=kwargs.get("cl_id", "TEST_CL"),
            service=kwargs.get("service", "tools"),
            exit_code=kwargs.get("exit_code", 1),
            channel=kwargs.get("channel") or "C0TESTCHANNEL",
            bot_name="MetaScuba",
            timestamp_utc=kwargs["now_utc"].isoformat(),
            status="SENT",
            dedup_key="test_dedup",
            reason=kwargs.get("reason", "Test reason"),
            http_status=200,
            session_title=kwargs.get("session_title"),
        )
        return 0, receipt

    def test_4_account_rotation_lifecycle(self) -> None:
        """Lifecycle: acct_1 exhaust -> recommends acct_2 -> activate acct_2 -> auto-recover."""
        t0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

        # 1. Initial Status -> acct_1 is ACTIVE
        r1 = pool_status(self.state_file, now_utc=t0)
        self.assertEqual(r1.exit_code, 0)
        self.assertIsNotNone(r1.active_account)
        self.assertEqual(r1.active_account["account_id"], "acct_1")
        self.assertEqual(r1.recommended_standby, "acct_2")

        # 2. Exhaust acct_1 -> 5h cooldown -> recommends acct_2 + sends MetaScuba alert (Exit 1)
        r2 = pool_exhaust(
            state_file=self.state_file,
            account_query="acct_1",
            now_utc=t0,
            alert_sender=self.mock_alert_sender,
        )
        self.assertEqual(r2.exit_code, 1)
        self.assertEqual(r2.recommended_standby, "acct_2")
        self.assertIn("resets", r2.message)
        self.assertIn("Switch AGY/Gemini to acct_2", r2.message)
        self.assertEqual(len(self.alerts_sent), 1)
        self.assertIn("Switch AGY/Gemini to acct_2", self.alerts_sent[0]["reason"])

        # 3. Status during cooldown without active -> Exit 1
        r3 = pool_status(self.state_file, now_utc=t0 + timedelta(hours=1))
        self.assertEqual(r3.exit_code, 1)
        self.assertEqual(r3.recommended_standby, "acct_2")

        # 4. Activate acct_2 -> Exit 0
        r4 = pool_activate(
            state_file=self.state_file,
            account_query="acct_2",
            now_utc=t0 + timedelta(hours=1),
        )
        self.assertEqual(r4.exit_code, 0)
        self.assertEqual(r4.active_account["account_id"], "acct_2")

        # 5. Status with acct_2 ACTIVE -> Exit 0
        r5 = pool_status(self.state_file, now_utc=t0 + timedelta(hours=2))
        self.assertEqual(r5.exit_code, 0)
        self.assertEqual(r5.active_account["account_id"], "acct_2")

        # 6. Auto-recovery after 5h01m -> acct_1 is promoted back to READY
        t_recovered = t0 + timedelta(hours=5, minutes=1)
        r6 = pool_status(self.state_file, now_utc=t_recovered)
        self.assertEqual(r6.exit_code, 0)
        valid, pool, _ = load_pool_state(self.state_file)
        self.assertTrue(valid)
        self.assertEqual(pool["acct_1"].state, "READY")
        self.assertIsNone(pool["acct_1"].cooldown_until_utc)

    def test_all_4_accounts_exhausted_global_cooldown(self) -> None:
        """When all 4 accounts are exhausted, reports earliest reset in IST (Exit 1)."""
        t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)

        # Exhaust acct_1 at t0 (resets at 15:00 UTC)
        pool_exhaust(self.state_file, "acct_1", t0, alert_sender=self.mock_alert_sender)
        # Exhaust acct_2 at t0 + 1h (resets at 16:00 UTC)
        pool_exhaust(self.state_file, "acct_2", t0 + timedelta(hours=1), alert_sender=self.mock_alert_sender)
        # Exhaust acct_3 at t0 + 2h (resets at 17:00 UTC)
        pool_exhaust(self.state_file, "acct_3", t0 + timedelta(hours=2), alert_sender=self.mock_alert_sender)
        # Exhaust acct_4 at t0 + 3h (resets at 18:00 UTC)
        r4 = pool_exhaust(self.state_file, "acct_4", t0 + timedelta(hours=3), alert_sender=self.mock_alert_sender)

        self.assertEqual(r4.exit_code, 1)
        self.assertIsNone(r4.recommended_standby)
        self.assertIn("All 4 Accounts Cooling Down", r4.message)
        self.assertIn("Next Reset: acct_1", r4.message)
        # 15:00 UTC in IST (+5:30) is 20:30 IST
        self.assertIn("20:30 IST", r4.message)

        # Status also reports Exit 1 with earliest reset
        st = pool_status(self.state_file, now_utc=t0 + timedelta(hours=3))
        self.assertEqual(st.exit_code, 1)
        self.assertIn("All 4 accounts cooling down", st.message)
        self.assertIn("20:30 IST", st.message)

    def test_cannot_activate_account_in_cooldown(self) -> None:
        """Attempting to activate an account currently in COOLDOWN returns Exit 1."""
        t0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        pool_exhaust(self.state_file, "acct_1", t0, alert_sender=self.mock_alert_sender)

        act = pool_activate(self.state_file, "acct_1", now_utc=t0 + timedelta(hours=1))
        self.assertEqual(act.exit_code, 1)
        self.assertIn("CANNOT_ACTIVATE", act.message)

    def test_corrupt_registry_fail_closed_exit_2(self) -> None:
        """Corrupt JSON or invalid schema fails closed with Exit 2."""
        self.state_file.write_text("NOT_VALID_JSON{{{", encoding="utf-8")
        st = pool_status(self.state_file, now_utc=datetime.now(timezone.utc))
        self.assertEqual(st.exit_code, 2)
        self.assertIn("CORRUPT_REGISTRY", st.message)

        ex = pool_exhaust(self.state_file, "acct_1", datetime.now(timezone.utc), alert_sender=self.mock_alert_sender)
        self.assertEqual(ex.exit_code, 2)

        act = pool_activate(self.state_file, "acct_1", datetime.now(timezone.utc))
        self.assertEqual(act.exit_code, 2)

    def test_cli_subcommands_exit_codes(self) -> None:
        """Tests CLI invocation for status, exhaust, and activate."""
        t0_str = "2026-11-29T12:00:00+00:00"

        # 1. status -> Exit 0
        code0 = main(["status", "--state-file", str(self.state_file), "--now", t0_str, "--json"])
        self.assertEqual(code0, 0)

        # 2. exhaust acct_1 -> Exit 1
        code1 = main(["exhaust", "--account", "acct_1", "--state-file", str(self.state_file), "--now", t0_str, "--json"])
        self.assertEqual(code1, 1)

        # 3. activate acct_2 -> Exit 0
        code_act = main(["activate", "--account", "acct_2", "--state-file", str(self.state_file), "--now", t0_str, "--json"])
        self.assertEqual(code_act, 0)

    def test_resolve_account_pool_channel_from_config_and_fail_closed_exit_2(self) -> None:
        """Resolves channel from .agents/slack_config.json and fails closed (Exit 2) on invalid/corrupt config."""
        repo_dir = Path(self.tmp_dir.name) / "repo"
        agents_dir = repo_dir / ".agents"
        agents_dir.mkdir(parents=True)
        (agents_dir / "slack_config.json").write_text(
            json.dumps({"channel_ids": {"account_pool": "C0POOL9999"}}),
            encoding="utf-8",
        )
        t0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        res_ok = pool_exhaust(
            state_file=self.state_file,
            account_query="acct_1",
            now_utc=t0,
            alert_sender=self.mock_alert_sender,
            repo_root=repo_dir,
        )
        self.assertEqual(res_ok.exit_code, 1)
        self.assertEqual(self.alerts_sent[-1]["channel"], "C0POOL9999")

        # Corrupt JSON routing config -> fail-closed Exit 2
        (agents_dir / "slack_config.json").write_text("{bad_json", encoding="utf-8")
        res_corrupt = pool_exhaust(
            state_file=self.state_file,
            account_query="acct_2",
            now_utc=t0,
            alert_sender=self.mock_alert_sender,
            repo_root=repo_dir,
        )
        self.assertEqual(res_corrupt.exit_code, 2)
        self.assertIn("INVALID_SLACK_ROUTING_CONFIG", res_corrupt.message)

        # Missing routing config when require_routing_config=True -> fail-closed Exit 2
        (agents_dir / "slack_config.json").unlink()
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("net.slack_routing.get_secret", return_value=""),
        ):
            with self.assertRaises(ValueError):
                resolve_account_pool_channel(repo_root=repo_dir, strict=True)
            code_fail = main([
                "exhaust",
                "--account", "acct_3",
                "--state-file", str(self.state_file),
                "--repo-root", str(repo_dir),
                "--require-routing-config",
                "--now", "2026-11-29T12:00:00+00:00",
                "--json",
            ])
            self.assertEqual(code_fail, 2)


if __name__ == "__main__":
    unittest.main()
