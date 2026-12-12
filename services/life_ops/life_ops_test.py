import os
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for //services/life_ops subsystem."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple
import unittest
from unittest.mock import patch, MagicMock
import urllib.request

from services.life_ops.models import (
    EmailReceipt,
    EscalationStatus,
    ExtractedMatchCandidate,
    GamifiedLedgerStats,
    LifeOpsCategory,
    LifeOpsItem,
    ReminderEvent,
    VerificationSource,
)
from services.life_ops.life_ops_valves import (
    PersistentLedger,
    award_gamified_xp,
    break_streak_on_overdue,
    calculate_due_countdown,
    compute_sha256_dedup_key,
    dedup_and_record_event,
    evaluate_escalation,
    generate_reminder_id,
    rotate_7gen_ledger_snapshots,
    validate_lifeops_item,
)
from services.life_ops.life_ops_reconciler import (
    LifeOpsReconciler,
    check_quarantine_settlement,
    check_tcc_sensor_gate,
    fetch_recent_email_receipts,
    has_reversal_or_decline,
    is_financial_sender,
    is_nach_bounce,
    parse_currency_amount,
    parse_email_currency_amount,
)
from services.life_ops.life_ops_notifier import (
    LifeOpsNotifier,
    build_pattern_1_countdown_quest,
    build_pattern_2_boss_fight,
    build_pattern_3_victory_stamp,
    build_pattern_4_revival_pulse,
    build_pattern_5_loot_verification,
    get_lifeops_credentials,
)
from services.life_ops.life_ops_engine import (
    process_escalations,
    verify_complete_data_lineage,
    write_heartbeat,
    main as engine_main,
)


class LifeOpsSubsystemTest(unittest.TestCase):
    """Deterministic Hermetic Unit Test Battery for LifeOps Subsystem."""

    def test_valid_lifeops_item_creation(self) -> None:
        """Valve 1: Asserts valid item creation with exact Decimal arithmetic."""
        now = datetime.now(timezone.utc)
        due = now + timedelta(days=15)
        item = LifeOpsItem(
            item_id="car_ins_2026",
            title="Comprehensive Car Insurance Renewal",
            category=LifeOpsCategory.INSURANCE,
            amount=Decimal("24500.00"),
            late_fee=Decimal("500.00"),
            total_payable=Decimal("25000.00"),
            due_date=due,
        )
        self.assertEqual(item.item_id, "car_ins_2026")
        self.assertEqual(item.category, LifeOpsCategory.INSURANCE)
        self.assertEqual(item.amount, Decimal("24500.00"))
        self.assertEqual(item.late_fee, Decimal("500.00"))
        self.assertEqual(item.total_payable, Decimal("25000.00"))
        self.assertEqual(item.status, EscalationStatus.PENDING)
        self.assertTrue(validate_lifeops_item(item))

    def test_valid_item_with_string_and_int_inputs(self) -> None:
        """Valve 1: Asserts string and int representations convert cleanly to 2-decimal Decimal."""
        now = datetime.now(timezone.utc)
        item = LifeOpsItem(
            item_id="medical_policy_01",
            title="Star Health Family Optima",
            category=LifeOpsCategory.INSURANCE,
            amount="32000",
            late_fee="0.00",
            total_payable=32000,
            due_date=now + timedelta(days=20),
        )
        self.assertEqual(item.amount, Decimal("32000.00"))
        self.assertEqual(item.late_fee, Decimal("0.00"))
        self.assertEqual(item.total_payable, Decimal("32000.00"))

    def test_negative_rejects_invalid_math(self) -> None:
        """Valve 5: Rejects models where amount + late_fee != total_payable."""
        now = datetime.now(timezone.utc)
        with self.assertRaises(ValueError):
            LifeOpsItem(
                item_id="bill_err_01",
                title="Electricity Bill",
                category=LifeOpsCategory.HOME_UTILITY,
                amount=Decimal("1500.00"),
                late_fee=Decimal("100.00"),
                total_payable=Decimal("1700.00"),  # Error: 1500 + 100 != 1700
                due_date=now + timedelta(days=5),
            )

    def test_negative_rejects_float_inputs(self) -> None:
        """Valve 5: Python float type is strictly banned across all currency inputs."""
        now = datetime.now(timezone.utc)
        with self.assertRaises(TypeError):
            LifeOpsItem(
                item_id="float_err_01",
                title="Medical Bill",
                category=LifeOpsCategory.INSURANCE,
                amount=12000.50,  # float banned
                late_fee=Decimal("0.00"),
                total_payable=Decimal("12000.50"),
                due_date=now + timedelta(days=10),
            )

    def test_negative_rejects_negative_amounts(self) -> None:
        """Valve 5: Negative amounts or late fees are rejected at model level."""
        now = datetime.now(timezone.utc)
        with self.assertRaises(ValueError):
            LifeOpsItem(
                item_id="neg_err_01",
                title="Credit Card Bill",
                category=LifeOpsCategory.CREDIT_CARD,
                amount=Decimal("-5000.00"),
                late_fee=Decimal("0.00"),
                total_payable=Decimal("-5000.00"),
                due_date=now + timedelta(days=3),
            )

    def test_all_8_category_escalation_curves(self) -> None:
        """Valve 4: Asserts category-specific escalation curves across all 8 canonical categories."""
        now = datetime(2026, 11, 28, 8, 30, 0, tzinfo=timezone.utc)

        def make_cat_item(cat: LifeOpsCategory, days: int, status: EscalationStatus = EscalationStatus.PENDING) -> LifeOpsItem:
            return LifeOpsItem(
                item_id=f"test_{cat.value}_{days}",
                title=f"Test {cat.value}",
                category=cat,
                amount=Decimal("1000.00"),
                late_fee=Decimal("0.00"),
                total_payable=Decimal("1000.00"),
                due_date=now + timedelta(days=days),
                status=status,
            )

        # 1. INSURANCE: T-30, T-15, daily T-7..T-1
        s, t = evaluate_escalation(make_cat_item(LifeOpsCategory.INSURANCE, 30), now)
        self.assertEqual(t, "T-30")
        s, t = evaluate_escalation(make_cat_item(LifeOpsCategory.INSURANCE, 15), now)
        self.assertEqual(t, "T-15")
        s, t = evaluate_escalation(make_cat_item(LifeOpsCategory.INSURANCE, 7), now)
        self.assertEqual(t, "T-7")

        # 2. TAX: T-30, T-15, daily T-7..T-1
        s, t = evaluate_escalation(make_cat_item(LifeOpsCategory.TAX, 15), now)
        self.assertEqual(t, "T-15")

        # 3. CREDIT_CARD: STATEMENT_PENDING holds; STATEMENT_GENERATED daily T-7..T-1
        cc_pending = make_cat_item(LifeOpsCategory.CREDIT_CARD, 5, status=EscalationStatus.STATEMENT_PENDING)
        s, t = evaluate_escalation(cc_pending, now)
        self.assertEqual(s, EscalationStatus.STATEMENT_PENDING)
        self.assertIsNone(t)
        cc_gen = make_cat_item(LifeOpsCategory.CREDIT_CARD, 5, status=EscalationStatus.STATEMENT_GENERATED)
        s, t = evaluate_escalation(cc_gen, now)
        self.assertEqual(t, "T-5")

        # 4. EMI_RECURRING: Daily T-5..T-1
        s, t = evaluate_escalation(make_cat_item(LifeOpsCategory.EMI_RECURRING, 5), now)
        self.assertEqual(t, "T-5")
        s, t = evaluate_escalation(make_cat_item(LifeOpsCategory.EMI_RECURRING, 6), now)
        self.assertIsNone(t)

        # 5. VEHICLE_COMPLIANCE: T-15, then daily T-7..T-1
        s, t = evaluate_escalation(make_cat_item(LifeOpsCategory.VEHICLE_COMPLIANCE, 15), now)
        self.assertEqual(t, "T-15")
        s, t = evaluate_escalation(make_cat_item(LifeOpsCategory.VEHICLE_COMPLIANCE, 3), now)
        self.assertEqual(t, "T-3")

        # 6. GOV_ID_RENEWAL: T-180, T-90, T-30, daily T-7..T-1
        s, t = evaluate_escalation(make_cat_item(LifeOpsCategory.GOV_ID_RENEWAL, 180), now)
        self.assertEqual(t, "T-180")
        s, t = evaluate_escalation(make_cat_item(LifeOpsCategory.GOV_ID_RENEWAL, 90), now)
        self.assertEqual(t, "T-90")

        # 7. HOME_UTILITY: T-60, T-30, daily T-7..T-1
        s, t = evaluate_escalation(make_cat_item(LifeOpsCategory.HOME_UTILITY, 60), now)
        self.assertEqual(t, "T-60")

        # 8. SUBSCRIPTION_TRAP: Daily T-7..T-1
        s, t = evaluate_escalation(make_cat_item(LifeOpsCategory.SUBSCRIPTION_TRAP, 4), now)
        self.assertEqual(t, "T-4")

        # OVERDUE universal across all
        s, t = evaluate_escalation(make_cat_item(LifeOpsCategory.HOME_UTILITY, -1), now)
        self.assertEqual(s, EscalationStatus.EXPIRED)
        self.assertEqual(t, "OVERDUE")

    def test_gamified_stats_and_xp_math(self) -> None:
        """Ledger: Gamified XP math, streak tracking, and level calculations."""
        stats = GamifiedLedgerStats()
        self.assertEqual(stats.level, 1)

        # +150 XP for DUAL_VERIFIED
        xp1 = award_gamified_xp(stats, VerificationSource.DUAL_VERIFIED)
        self.assertEqual(xp1, 150)
        self.assertEqual(stats.total_xp, 150)
        self.assertEqual(stats.clean_streak_days, 1)

        # +100 XP for IMESSAGE_ONLY
        xp2 = award_gamified_xp(stats, VerificationSource.IMESSAGE_ONLY)
        self.assertEqual(xp2, 100)
        self.assertEqual(stats.total_xp, 250)
        self.assertEqual(stats.clean_streak_days, 2)

        # Level up at >= 500 XP
        award_gamified_xp(stats, VerificationSource.DUAL_VERIFIED)  # +150 -> 400
        award_gamified_xp(stats, VerificationSource.DUAL_VERIFIED)  # +150 -> 550
        self.assertEqual(stats.total_xp, 550)
        self.assertEqual(stats.level, 2)

        # Overdue breaks streak to 0
        break_streak_on_overdue(stats)
        self.assertEqual(stats.clean_streak_days, 0)

    def test_rolling_7gen_ledger_snapshots(self) -> None:
        """Ledger: Rolling 7-generation checksummed backup snapshots."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_file = Path(tmp_dir) / "ledger.json"
            ledger_file.write_text('{"v": 1}', encoding="utf-8")

            # Rotate 3 times
            for i in range(1, 4):
                rotate_7gen_ledger_snapshots(ledger_file)
                ledger_file.write_text(f'{{"v": {i+1}}}', encoding="utf-8")

            self.assertTrue(ledger_file.with_suffix(".json.bak.1").is_file())
            self.assertTrue(Path(str(ledger_file) + ".bak.1.sha256").is_file() or Path(str(ledger_file.with_suffix(".json.bak.1")) + ".sha256").is_file())

    def test_reconciler_tcc_sensor_gate_fails_closed(self) -> None:
        """Reconciler: TCC sqlite3.OperationalError fails closed with Exit 2."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            fake_db = Path(tmp_dir) / "chat.db"
            fake_db.touch(mode=0o000)  # Unreadable to simulate TCC block

            with patch("services.life_ops.life_ops_reconciler.check_tcc_sensor_gate", return_value=False):
                ledger = PersistentLedger(Path(tmp_dir) / "ledger.json")
                reconciler = LifeOpsReconciler(ledger, chat_db_path=fake_db)
                with self.assertRaises(PermissionError):
                    reconciler.run_reconciliation()

    def test_reconciler_15min_quarantine_rejects_reversals(self) -> None:
        """Reconciler: 15-min quarantine detects decline/reversal and blocks false settlement."""
        text_debit = "Sent Rs.1500.00 to TPDDL Electricity Bill"
        text_reversal = "UPI payment of Rs.1500.00 failed and reversed to your account"

        self.assertTrue(has_reversal_or_decline(text_reversal))
        self.assertFalse(has_reversal_or_decline(text_debit))

        clean = check_quarantine_settlement(
            tx_time_utc=datetime.now(timezone.utc),
            now_utc=datetime.now(timezone.utc),
            subsequent_texts=[text_reversal],
        )
        self.assertFalse(clean)

    def test_reconciler_nach_bounce_instant_boss_fight(self) -> None:
        """Reconciler: NACH / e-Mandate failure escalates instantly to Pattern 2 BOSS FIGHT."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_path = Path(tmp_dir) / "ledger.json"
            ledger = PersistentLedger(ledger_path)

            now = datetime.now(timezone.utc)
            item = LifeOpsItem(
                item_id="harden_emi",
                title="HDFC Home Loan EMI",
                category=LifeOpsCategory.EMI_RECURRING,
                amount=Decimal("45000.00"),
                late_fee=Decimal("0.00"),
                total_payable=Decimal("45000.00"),
                due_date=now + timedelta(days=5),
            )
            ledger.save([item], GamifiedLedgerStats(), {})

            mock_msgs = [
                {
                    "rowid": 1,
                    "text": "E-Mandate / NACH auto-debit of Rs.45000.00 for HDFC Home Loan bounced due to insufficient balance",
                    "sender": "HDFCBK-S",
                    "timestamp_utc": now,
                }
            ]

            reconciler = LifeOpsReconciler(ledger)
            res = reconciler.run_reconciliation(mock_messages=mock_msgs, now_utc=now)

            self.assertEqual(len(res["boss_fight_escalations"]), 1)
            self.assertEqual(res["boss_fight_escalations"][0].item_id, "harden_emi")
            self.assertEqual(res["boss_fight_escalations"][0].status, EscalationStatus.EXPIRED)

    def test_reconciler_zero_click_auto_close_and_cycle_roll(self) -> None:
        """Reconciler: Zero-click auto-close on exact amount match with recurrence roll forward."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_path = Path(tmp_dir) / "ledger.json"
            ledger = PersistentLedger(ledger_path)

            now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
            item = LifeOpsItem(
                item_id="tpddl_power",
                title="TPDDL Electricity Bill",
                category=LifeOpsCategory.HOME_UTILITY,
                amount=Decimal("1320.00"),
                late_fee=Decimal("0.00"),
                total_payable=Decimal("1320.00"),
                due_date=now + timedelta(days=3),
                recurrence_days=30,
            )
            ledger.save([item], GamifiedLedgerStats(), {})

            mock_msgs = [
                {
                    "rowid": 100,
                    "text": "Sent Rs.1320.00 from HDFC Bank A/c 2577 To TPDDL Electricity Bill Ref 186381596475",
                    "sender": "HDFCBK-S",
                    "timestamp_utc": now,
                }
            ]

            reconciler = LifeOpsReconciler(ledger)
            res = reconciler.run_reconciliation(mock_messages=mock_msgs, now_utc=now)

            self.assertEqual(len(res["auto_settled"]), 1)
            settled_item, src, xp = res["auto_settled"][0]
            self.assertEqual(settled_item.item_id, "tpddl_power")
            self.assertEqual(src, VerificationSource.IMESSAGE_ONLY)
            self.assertEqual(xp, 100)

            # Rolled forward 30 days
            items_reloaded, stats, _ = ledger.load()
            self.assertEqual(items_reloaded[0].due_date.date(), (now + timedelta(days=33)).date())

    def test_reconciler_ambiguous_candidate_hold(self) -> None:
        """Reconciler: Partial or non-exact amount match holds as Pattern 5 candidate."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_path = Path(tmp_dir) / "ledger.json"
            ledger = PersistentLedger(ledger_path)

            now = datetime.now(timezone.utc)
            item = LifeOpsItem(
                item_id="airtel_fib",
                title="Airtel Broadband Wi-Fi",
                category=LifeOpsCategory.HOME_UTILITY,
                amount=Decimal("1178.00"),
                late_fee=Decimal("0.00"),
                total_payable=Decimal("1178.00"),
                due_date=now + timedelta(days=2),
            )
            ledger.save([item], GamifiedLedgerStats(), {})

            mock_msgs = [
                {
                    "rowid": 101,
                    "text": "Paid Rs.999.00 to Airtel Broadband via UPI",
                    "sender": "AIRTEL",
                    "timestamp_utc": now,
                }
            ]

            reconciler = LifeOpsReconciler(ledger)
            res = reconciler.run_reconciliation(mock_messages=mock_msgs, now_utc=now)

            self.assertEqual(len(res["ambiguous_candidates"]), 1)
            cand = res["ambiguous_candidates"][0]
            self.assertEqual(cand.item_id, "airtel_fib")
            self.assertEqual(cand.amount, Decimal("999.00"))

    def test_notifier_zero_cross_service_bleed_metascuba(self) -> None:
        """Notifier: Routing to MetaScuba (C0CBC1TMQM7) hard-raises PermissionError."""
        with self.assertRaises(PermissionError):
            LifeOpsNotifier(channel_id="C0CBC1TMQM7")
        with self.assertRaises(PermissionError):
            LifeOpsNotifier(channel_id="#meta-scuba-ui-watchdog")

    def test_all_5_block_kit_pattern_templates(self) -> None:
        """Notifier: Validates structural schema of all 5 visual Block Kit silhouettes."""
        now = datetime.now(timezone.utc)
        stats = GamifiedLedgerStats(clean_streak_days=12, total_xp=850)
        item = LifeOpsItem(
            item_id="sample_car",
            title="Tata Nexon Comprehensive Insurance",
            category=LifeOpsCategory.INSURANCE,
            amount=Decimal("18000.00"),
            late_fee=Decimal("0.00"),
            total_payable=Decimal("18000.00"),
            due_date=now + timedelta(days=7),
            proof_snippet="Paid Rs.18000 to Tata AIG Ref 99**12",
        )

        # Pattern 1: COUNTDOWN QUEST
        b1 = build_pattern_1_countdown_quest(item, days_left=7, stats=stats)
        self.assertEqual(b1[0]["type"], "header")
        self.assertIn("T-7 DAYS", b1[0]["text"]["text"])
        self.assertIn("₹18000.00", b1[0]["text"]["text"])
        self.assertEqual(b1[1]["type"], "divider")
        self.assertEqual(b1[2]["type"], "section")
        self.assertEqual(len(b1[2]["text"]["text"].splitlines()), 2)

        # Pattern 2: BOSS FIGHT
        b2 = build_pattern_2_boss_fight(item, stats, days_overdue=2)
        self.assertEqual(b2[0]["type"], "header")
        self.assertIn("BOSS FIGHT", b2[0]["text"]["text"])
        self.assertIn("₹18000.00", b2[0]["text"]["text"])
        self.assertEqual(b2[1]["type"], "divider")
        self.assertEqual(b2[2]["type"], "section")
        self.assertNotIn("# ₹", b2[2]["text"]["text"])
        self.assertEqual(len(b2[2]["text"]["text"].splitlines()), 2)

        # Pattern 3: VICTORY STAMP (Buttonless)
        b3 = build_pattern_3_victory_stamp(item, VerificationSource.DUAL_VERIFIED, xp_gained=150, stats=stats)
        self.assertEqual(b3[0]["type"], "header")
        self.assertIn("🏆 SETTLED", b3[0]["text"]["text"])
        self.assertIn("₹18000.00", b3[0]["text"]["text"])
        self.assertEqual(b3[1]["type"], "divider")
        self.assertEqual(b3[2]["type"], "section")
        self.assertEqual(len(b3[2]["text"]["text"].splitlines()), 2)
        self.assertFalse(any(b["type"] == "actions" for b in b3))

        # Pattern 4: REVIVAL PULSE
        b4 = build_pattern_4_revival_pulse(attempt=1, exit_code=0)
        self.assertEqual(b4[0]["type"], "header")
        self.assertIn("REVIVED & READY TO BANG ON", b4[0]["text"]["text"])
        self.assertIn("₹", b4[0]["text"]["text"])
        self.assertEqual(b4[1]["type"], "divider")
        self.assertEqual(b4[2]["type"], "section")
        self.assertEqual(len(b4[2]["text"]["text"].splitlines()), 2)

        # Pattern 5: LOOT VERIFICATION
        cand = ExtractedMatchCandidate(
            match_id="cand_123",
            item_id=item.item_id,
            source=VerificationSource.IMESSAGE_ONLY,
            sender="HDFCBK-S",
            amount=Decimal("18000.00"),
            timestamp_utc=now,
            raw_snippet="Debited Rs.18000",
        )
        b5 = build_pattern_5_loot_verification(cand)
        self.assertEqual(b5[0]["type"], "header")
        self.assertIn("VERIFY EXTRACTION", b5[0]["text"]["text"])
        self.assertIn("₹18000.00", b5[0]["text"]["text"])
        self.assertEqual(b5[1]["type"], "divider")
        self.assertEqual(b5[2]["type"], "section")
        self.assertEqual(len(b5[2]["text"]["text"].splitlines()), 2)

    def test_verify_data_lineage_probe(self) -> None:
        """Lineage: Asserts 8-edge data lineage matrix verification function."""
        repo_root = Path(__file__).resolve().parent.parent.parent
        all_wired, matrix = verify_complete_data_lineage(repo_root=repo_root)
        self.assertEqual(len(matrix), 8)
        self.assertEqual(matrix["reconciler_module"], 1)
        self.assertEqual(matrix["models_schema"], 1)
        self.assertEqual(matrix["valves_file_lock"], 1)
        self.assertEqual(matrix["engine_traced"], 1)
        self.assertEqual(matrix["notifier_slack"], 1)
        self.assertEqual(matrix["headless_healer"], 1)

    def test_engine_main_verify_lineage_cli(self) -> None:
        """Engine CLI: --verify-lineage returns Exit 0 on clean monorepo."""
        code = engine_main(["--verify-lineage"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()


class LifeOpsManifestAndBootstrapTest(unittest.TestCase):
    """Hermetic unit tests for Slack App Manifest Provisioner and Auth Bootstrapper."""

    def test_manifest_schema_and_zero_cross_service_bleed(self) -> None:
        """Manifest: Asserts canonical Slack App manifest structure and zero MetaScuba drift."""
        manifest_path = Path(__file__).resolve().parent / "lifeops_sentinel_manifest.json"
        self.assertTrue(manifest_path.is_file())

        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(data["display_information"]["name"], "LifeOps Sentinel")
        self.assertTrue(data["settings"]["socket_mode_enabled"])
        self.assertTrue(data["settings"]["interactivity"]["is_enabled"])
        self.assertIn("chat:write", data["oauth_config"]["scopes"]["bot"])
        self.assertIn("im:write", data["oauth_config"]["scopes"]["bot"])

        raw_str = json.dumps(data)
        self.assertNotIn("C0CBC1TMQM7", raw_str)
        self.assertNotIn("meta-scuba", raw_str.lower())

    def test_provision_manifest_mock_create_and_update(self) -> None:
        """Provisioner: Verifies apps.manifest.create and apps.manifest.update execution."""
        from services.life_ops.life_ops_manifest_bootstrap import provision_manifest

        # Create
        with patch("services.life_ops.life_ops_manifest_bootstrap.post_slack_api", return_value={"ok": True, "app_id": "A123456"}):
            code, res = provision_manifest(config_token="mock-slack-config-token")
            self.assertEqual(code, 0)
            self.assertEqual(res.get("app_id"), "A123456")

        # Update
        with patch("services.life_ops.life_ops_manifest_bootstrap.post_slack_api", return_value={"ok": True}):
            code, res = provision_manifest(config_token="mock-slack-config-token", app_id="A123456")
            self.assertEqual(code, 0)
            self.assertTrue(res.get("ok"))

    def test_bootstrap_auth_persists_env_and_updates_launchdaemon(self) -> None:
        """Bootstrap: Resolves bot identity, persists 0600 .env, and updates LaunchDaemon plist."""
        from services.life_ops.life_ops_manifest_bootstrap import bootstrap_auth, load_env_file

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            env_file = tmp_path / ".env"
            fake_plist = tmp_path / "pulse.plist"
            fake_plist.write_bytes(
                b'<?xml version="1.0" encoding="UTF-8"?>\n'
                b'<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                b'<plist version="1.0">\n<dict>\n'
                b'    <key>EnvironmentVariables</key>\n    <dict/>\n'
                b'</dict>\n</plist>'
            )

            mock_auth = {"ok": True, "user_id": "U08TESTUSER", "bot_id": "B08TESTBOT"}
            mock_conv = {"ok": True, "channel": {"id": "C08TESTCHAN", "name": "life-ops"}}

            def mock_post(endpoint, token, payload=None):
                if endpoint == "auth.test":
                    return mock_auth
                elif endpoint == "conversations.create":
                    return mock_conv
                return {"ok": True}

            with patch("services.life_ops.life_ops_manifest_bootstrap.post_slack_api", side_effect=mock_post), \
                 patch("services.life_ops.life_ops_manifest_bootstrap.ENV_FILE", env_file):
                code, res = bootstrap_auth(
                    bot_token="xoxb-" + "test-token",
                    app_token="xapp-test-token",
                    pulse_plist_path=fake_plist,
                )
                self.assertEqual(code, 0)
                self.assertEqual(res["channel_id"], "C08TESTCHAN")
                self.assertEqual(res["bot_user_id"], "U08TESTUSER")
                self.assertTrue(env_file.is_file())

                # Assert 0600 file permissions
                mode = env_file.stat().st_mode & 0o777
                self.assertEqual(mode, 0o600)

                # Verify env loaded
                loaded = load_env_file(env_file)
                self.assertEqual(loaded.get("LIFEOPS_SLACK_BOT_TOKEN"), "xoxb-" + "test-token")
                self.assertEqual(loaded.get("LIFEOPS_SLACK_CHANNEL_ID"), "C08TESTCHAN")

    def test_bootstrap_auth_fails_closed_when_tokens_missing(self) -> None:
        """Bootstrap: Fails closed with Exit 2 when bot token is absent."""
        from services.life_ops.life_ops_manifest_bootstrap import bootstrap_auth

        with patch.dict(os.environ, {}, clear=True), \
             patch("services.life_ops.life_ops_manifest_bootstrap.ENV_FILE", Path("/tmp/nonexistent_env")):
            code, res = bootstrap_auth(bot_token=None)
            self.assertEqual(code, 2)
            self.assertEqual(res.get("status"), "MISSING_TOKENS")

    def test_fetch_recent_email_receipts_apple_mail_fixture(self) -> None:
        """Email Sensor: Queries Apple Mail Envelope Index fixture and parses exact INR Decimal."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            db_file = tmp_path / "Envelope Index"
            conn = sqlite3.connect(str(db_file))
            conn.executescript("""
                CREATE TABLE messages (
                    ROWID INTEGER PRIMARY KEY,
                    date_received INTEGER,
                    sender INTEGER,
                    subject INTEGER,
                    mailbox INTEGER,
                    deleted INTEGER DEFAULT 0
                );
                CREATE TABLE subjects (ROWID INTEGER PRIMARY KEY, subject TEXT);
                CREATE TABLE addresses (ROWID INTEGER PRIMARY KEY, address TEXT, comment TEXT);
                CREATE TABLE mailboxes (ROWID INTEGER PRIMARY KEY, url TEXT);

                INSERT INTO addresses VALUES (1, 'alerts@hdfcbank.net', 'HDFC Bank');
                INSERT INTO subjects VALUES (1, 'Payment receipt for Rs. 4,500.00 via UPI to Tata Power');
                INSERT INTO mailboxes VALUES (1, 'imap://vtuli1990@gmail.com@imap.gmail.com/INBOX');
                INSERT INTO messages VALUES (101, 786000000, 1, 1, 1, 0);

                INSERT INTO addresses VALUES (2, 'taxinfo@incometax.gov.in', 'IT Dept');
                INSERT INTO subjects VALUES (2, 'Challan payment confirmed of ₹ 25,000.00');
                INSERT INTO mailboxes VALUES (2, 'imap://tuli@vanquishnutrition.com@imap.gmail.com/INBOX');
                INSERT INTO messages VALUES (102, 786000100, 2, 2, 2, 0);
            """)
            conn.commit()
            conn.close()

            receipts = fetch_recent_email_receipts(lookback_hours=72, apple_mail_path=db_file)
            self.assertEqual(len(receipts), 2)
            self.assertEqual(receipts[0].amount, Decimal("25000.00"))
            self.assertEqual(receipts[0].source_store, "APPLE_MAIL")
            self.assertEqual(receipts[1].amount, Decimal("4500.00"))
            self.assertEqual(receipts[1].source_store, "APPLE_MAIL")

    def test_reconciler_promotes_dual_verified_when_both_sms_and_email_match(self) -> None:
        """Reconciler: Promotes item to DUAL_VERIFIED (+100 XP) when both iMessage & Email match."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            ledger_file = tmp_path / "test_ledger.json"
            ledger = PersistentLedger(ledger_path=ledger_file)

            now = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
            item = LifeOpsItem(
                item_id="bill_tata_power_01",
                title="Tata Power Electricity Bill",
                category=LifeOpsCategory.HOME_UTILITY,
                amount=Decimal("4500.00"),
                late_fee=Decimal("0.00"),
                total_payable=Decimal("4500.00"),
                due_date=now + timedelta(days=2),
                status=EscalationStatus.NOTIFIED,
            )
            stats = GamifiedLedgerStats(clean_streak_days=10, total_xp=500)
            ledger.save([item], stats, {})

            mock_messages = [{
                "rowid": 1,
                "text": "Rs. 4,500.00 debited from HDFC A/C for Tata Power electricity",
                "timestamp_utc": now,
                "sender": "HDFCBK",
            }]
            mock_emails = [EmailReceipt(
                receipt_id="mail:apple:101",
                sender="alerts@hdfcbank.net",
                subject="Payment receipt for Rs. 4,500.00 to Tata Power",
                amount=Decimal("4500.00"),
                timestamp_utc=now,
                proof_snippet="[alerts@hdfcbank.net] Payment receipt",
                source_store="APPLE_MAIL",
                dedup_hash="hash123",
            )]

            reconciler = LifeOpsReconciler(ledger)
            res = reconciler.run_reconciliation(
                mock_messages=mock_messages,
                mock_emails=mock_emails,
                now_utc=now,
            )

            settled = res["auto_settled"]
            self.assertEqual(len(settled), 1)
            settled_item, source, xp = settled[0]
            self.assertEqual(source, VerificationSource.DUAL_VERIFIED)
            self.assertEqual(settled_item.status, EscalationStatus.SETTLED)
            self.assertEqual(xp, 150)
            self.assertTrue(settled_item.proof_snippet.startswith("[DUAL]"))

    def test_reconciler_quarantines_business_receipts_from_settling_personal_items(self) -> None:
        """Quarantine Gate: BUSINESS_ME & BUSINESS_VQ receipts never settle personal obligations."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            ledger_file = tmp_path / "test_ledger.json"
            ledger = PersistentLedger(ledger_path=ledger_file)

            now = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
            item = LifeOpsItem(
                item_id="personal_insurance_01",
                title="HDFC Ergo Health Insurance Premium",
                category=LifeOpsCategory.INSURANCE,
                amount=Decimal("15000.00"),
                late_fee=Decimal("0.00"),
                total_payable=Decimal("15000.00"),
                due_date=now + timedelta(days=5),
                status=EscalationStatus.PENDING,
            )
            stats = GamifiedLedgerStats(clean_streak_days=5, total_xp=200)
            ledger.save([item], stats, {})

            # 1. Muscle Engineer Business Receipt (Quarantined)
            me_receipt = EmailReceipt(
                receipt_id="mail:apple:201",
                sender="billing@muscleengineer.com",
                subject="Payment receipt for Rs. 15,000.00 to HDFC vendor",
                amount=Decimal("15000.00"),
                timestamp_utc=now,
                proof_snippet="[billing@muscleengineer.com] ME Payment",
                source_store="APPLE_MAIL",
                dedup_hash="hash_me_01",
                account_tag="BUSINESS_ME",
                quarantined=True,
            )

            # 2. Vanquish Nutrition Business Quotation Receipt (Quarantined)
            vq_receipt = EmailReceipt(
                receipt_id="mail:apple:202",
                sender="sales@vanquishnutrition.com",
                subject="Consignment invoice Rs. 15,000.00 for Raw Material",
                amount=Decimal("15000.00"),
                timestamp_utc=now,
                proof_snippet="[sales@vanquishnutrition.com] VQ Consignment",
                source_store="APPLE_MAIL",
                dedup_hash="hash_vq_01",
                account_tag="BUSINESS_VQ",
                quarantined=True,
            )

            reconciler = LifeOpsReconciler(ledger)
            res = reconciler.run_reconciliation(
                mock_messages=[],
                mock_emails=[me_receipt, vq_receipt],
                now_utc=now,
            )

            # Assert ZERO auto-settled items because business receipts are quarantined
            self.assertEqual(len(res["auto_settled"]), 0)

            # Item must remain in PENDING status
            items, _, _ = ledger.load()
            self.assertEqual(items[0].status, EscalationStatus.PENDING)
            self.assertIsNone(items[0].last_settled_at)

    def test_delete_slack_message_refuses_metascuba(self) -> None:
        """Zero Bleed Gate: delete_message hard-refuses MetaScuba channel."""
        notifier = LifeOpsNotifier(bot_token="test-token")
        with self.assertRaises(PermissionError):
            notifier.delete_message(channel="C0CBC1TMQM7", ts="1234567890.123456")

    def test_headless_healer_zero_cross_service_bleed_life_ops(self) -> None:
        """Zero-Bleed Healer Gate: --service life_ops routes strictly to #life-ops / @tuli and never MetaScuba."""
        if os.environ.get("_HEADLESS_HEAL_ACTIVE") == "1":
            return
        from production.headless_healer import heal_service_parity

        repo_root = Path(__file__).resolve().parent.parent.parent
        sent_requests: list[dict] = []

        def mock_transport(req: Any, timeout: float) -> Tuple[int, str]:
            data = json.loads(req.data.decode("utf-8"))
            sent_requests.append(data)
            return 200, json.dumps({"ok": True, "ts": "1795952000.000100"})

        import subprocess
        mock_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout="OK", stderr="")
        with patch("production.metascuba_alert.dispatch_metascuba_alert") as mock_metascuba, \
             patch("production.headless_healer.subprocess.run", return_value=mock_proc):
            # 1. Test HEAL_CONFIRMED routing
            receipt = heal_service_parity(
                service_dir=repo_root / "services/life_ops",
                repo_root=repo_root,
                max_attempts=2,
                alert_transport=mock_transport,
            )
            self.assertTrue(receipt.success)
            self.assertEqual(receipt.exit_code, 0)
            self.assertIn("HEAL_CONFIRMED", receipt.reason)

            # Assert MetaScuba was NEVER called
            mock_metascuba.assert_not_called()

            # Assert alerts were sent to #life-ops (C0CMQFZNE4W) and/or @tuli (U0AE2LJRVME)
            self.assertTrue(len(sent_requests) > 0)
            for req_data in sent_requests:
                chan = req_data.get("channel")
                self.assertIn(chan, ("C0CMQFZNE4W", "U0AE2LJRVME", "#life-ops"))
                self.assertNotIn("C0CBC1TMQM7", str(chan))
                self.assertNotIn("metascuba", str(chan).lower())

            # 2. Test Breach Escalation routing (Protected path mutation blocked)
            sent_requests.clear()
            receipt_esc = heal_service_parity(
                service_dir=repo_root / "services/life_ops",
                repo_root=repo_root,
                max_attempts=2,
                target_paths=["OWNERS", "bin/piper"],
                alert_transport=mock_transport,
            )
            self.assertFalse(receipt_esc.success)
            self.assertEqual(receipt_esc.exit_code, 1)

            # Assert MetaScuba was STILL never called
            mock_metascuba.assert_not_called()
            self.assertTrue(len(sent_requests) > 0)
            for req_data in sent_requests:
                chan = req_data.get("channel")
                self.assertIn(chan, ("C0CMQFZNE4W", "U0AE2LJRVME", "#life-ops"))
                self.assertNotIn("C0CBC1TMQM7", str(chan))

    def test_notebook_sync_atomic_stamping_and_remote_handling(self) -> None:
        """5th Pipe: Runbook stamping + remote upload handling + fail-closed under --require-remote."""
        from services.life_ops.notebook_sync import sync_notebook, stamp_runbook_header, NOTEBOOK_ID

        repo_root = Path(__file__).resolve().parent.parent.parent
        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_rb = Path(tmp_dir) / "life_ops_master_runbook_sre_architecture.md"
            initial_content = (
                "# 🏛️ LifeOps Sentinel: Master SRE Architecture & 8-Edge Lineage Runbook\n\n"
                "> **Service:** `//services/life_ops`  \n"
                "> **Archetype:** `Archetype B: Signal/Pattern Engine`\n\n"
                "---\n\n"
                "## 1. Overview\nDeterministic living architecture test.\n"
            )
            temp_rb.write_text(initial_content, encoding="utf-8")

            sent_slack: list[dict] = []

            def mock_slack(req: Any, timeout: float) -> Tuple[int, str]:
                sent_slack.append(json.loads(req.data.decode("utf-8")))
                return 200, json.dumps({"ok": True, "ts": "1795952000.000200"})

            # 1. Local Stamped Ready (--allow-offline)
            code, receipt = sync_notebook(
                repo_root=repo_root,
                runbook_path=temp_rb,
                allow_offline=True,
                require_remote=False,
                slack_transport=mock_slack,
            )
            self.assertEqual(code, 0)
            self.assertEqual(receipt["status"], "LOCAL_STAMPED_READY")
            self.assertEqual(receipt["notebook_id"], NOTEBOOK_ID)
            self.assertTrue(len(receipt["sha256"]) > 0)

            stamped_text = temp_rb.read_text(encoding="utf-8")
            self.assertIn("<!-- LIFEOPS_NOTEBOOK_SYNC_START -->", stamped_text)
            self.assertIn("Live Master SHA", stamped_text)
            self.assertIn("8-Edge Lineage", stamped_text)
            self.assertIn("Runbook SHA-256", stamped_text)
            self.assertIn(NOTEBOOK_ID, stamped_text)

            # Assert Slack notification targeted C0CMQFZNE4W without MetaScuba bleed
            self.assertTrue(len(sent_slack) > 0)
            self.assertEqual(sent_slack[-1]["channel"], "C0CMQFZNE4W")
            self.assertNotIn("C0CBC1TMQM7", json.dumps(sent_slack[-1]))

            # 2. Fail-Closed under --require-remote when credentials missing
            # Ensure no remote credentials in environment
            with patch.dict(os.environ, {"LIFEOPS_NOTEBOOK_TOKEN": "", "NOTEBOOKLM_TOKEN": "", "GDRIVE_API_KEY": ""}):
                code_remote_fail, receipt_fail = sync_notebook(
                    repo_root=repo_root,
                    runbook_path=temp_rb,
                    allow_offline=False,
                    require_remote=True,
                )
                self.assertEqual(code_remote_fail, 2)
                self.assertEqual(receipt_fail["status"], "MISSING_CREDENTIALS_FAIL_CLOSED")

            # 3. Successful Remote Upload (Mocked HTTP 200)
            sent_remote: list[dict] = []

            def mock_remote_200(req: urllib.request.Request, timeout: float) -> Tuple[int, str]:
                sent_remote.append(json.loads(req.data.decode("utf-8")))
                return 200, json.dumps({"ok": True, "status": "UPLOAD_SUCCESS"})

            code_remote_ok, receipt_ok = sync_notebook(
                repo_root=repo_root,
                runbook_path=temp_rb,
                require_remote=True,
                remote_transport=mock_remote_200,
                slack_transport=mock_slack,
            )
            self.assertEqual(code_remote_ok, 0)
            self.assertEqual(receipt_ok["status"], "REMOTE_SYNC_CONFIRMED")
            self.assertEqual(len(sent_remote), 1)
            self.assertEqual(sent_remote[0]["notebook_id"], NOTEBOOK_ID)
            self.assertIn("sha256", sent_remote[0])

    def test_apple_mail_mailbox_url_quarantines_vq_and_extracts_recipient(self) -> None:
        """Apple Mail Sensor: Extracts recipient from mb.url, quarantines VQ mailbox, honors lookback."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            db_file = tmp_path / "Envelope Index"
            conn = sqlite3.connect(str(db_file))
            conn.executescript("""
                CREATE TABLE messages (
                    ROWID INTEGER PRIMARY KEY,
                    date_received INTEGER,
                    sender INTEGER,
                    subject INTEGER,
                    mailbox INTEGER,
                    deleted INTEGER DEFAULT 0
                );
                CREATE TABLE subjects (ROWID INTEGER PRIMARY KEY, subject TEXT);
                CREATE TABLE addresses (ROWID INTEGER PRIMARY KEY, address TEXT, comment TEXT);
                CREATE TABLE mailboxes (ROWID INTEGER PRIMARY KEY, url TEXT);

                INSERT INTO addresses VALUES (1, 'alerts@hdfcbank.net', 'HDFC Bank');
                INSERT INTO subjects VALUES (1, 'Payment receipt for Rs. 4,500.00 via UPI to Tata Power');
                INSERT INTO mailboxes VALUES (1, 'imap://vtuli1990@gmail.com@imap.gmail.com/INBOX');
                INSERT INTO messages VALUES (101, 786000000, 1, 1, 1, 0);

                INSERT INTO addresses VALUES (2, 'taxinfo@incometax.gov.in', 'IT Dept');
                INSERT INTO subjects VALUES (2, 'Challan payment confirmed of Rs. 25,000.00');
                INSERT INTO mailboxes VALUES (2, 'imap://tuli@vanquishnutrition.com@imap.gmail.com/INBOX');
                INSERT INTO messages VALUES (102, 786000100, 2, 2, 2, 0);
            """)
            conn.commit()
            conn.close()

            receipts = fetch_recent_email_receipts(lookback_hours=72, apple_mail_path=db_file)
            self.assertEqual(len(receipts), 2)
            vq_rec = next(r for r in receipts if r.amount == Decimal("25000.00"))
            personal_rec = next(r for r in receipts if r.amount == Decimal("4500.00"))
            self.assertEqual(vq_rec.recipient, "tuli@vanquishnutrition.com")
            self.assertEqual(vq_rec.account_tag, "BUSINESS_VQ")
            self.assertTrue(vq_rec.quarantined)
            self.assertEqual(personal_rec.recipient, "vtuli1990@gmail.com")
            self.assertEqual(personal_rec.account_tag, "PERSONAL")
            self.assertFalse(personal_rec.quarantined)

            # Lookback window filter when explicit now_utc is provided
            future_now = datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc)
            filtered = fetch_recent_email_receipts(
                lookback_hours=72,
                apple_mail_path=db_file,
                now_utc=future_now,
            )
            self.assertEqual(len(filtered), 0)

    def test_outlook_sqlite_sensor_redacts_digits_and_deduplicates_across_stores(self) -> None:
        """Outlook Sensor: Queries Mail table, redacts digits, quarantines KME without false-positives, deduplicates."""
        from services.life_ops.life_ops_reconciler import classify_email_account_tag

        tag_ack, q_ack = classify_email_account_tag("alerts@hdfcbank.net", "Payment acknowledgement Rs. 1500.00")
        self.assertEqual(tag_ack, "PERSONAL")
        self.assertFalse(q_ack)

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            apple_db = tmp_path / "Envelope Index"
            outlook_db = tmp_path / "Outlook.sqlite"

            ts_epoch = 1764307200  # 2025-11-28T05:20:00Z
            apple_ts = ts_epoch - 978307200

            ac = sqlite3.connect(str(apple_db))
            ac.executescript(f"""
                CREATE TABLE messages (ROWID INTEGER PRIMARY KEY, date_received INTEGER, sender INTEGER, subject INTEGER, mailbox INTEGER, deleted INTEGER DEFAULT 0);
                CREATE TABLE subjects (ROWID INTEGER PRIMARY KEY, subject TEXT);
                CREATE TABLE addresses (ROWID INTEGER PRIMARY KEY, address TEXT);
                CREATE TABLE mailboxes (ROWID INTEGER PRIMARY KEY, url TEXT);
                INSERT INTO addresses VALUES (1, 'alerts@hdfcbank.net');
                INSERT INTO subjects VALUES (1, 'Paid Rs. 2,500.00 for Airtel Fiber Acct 9876543210');
                INSERT INTO mailboxes VALUES (1, 'imap://vtuli1990@gmail.com@imap.gmail.com/INBOX');
                INSERT INTO messages VALUES (1, {apple_ts}, 1, 1, 1, 0);
            """)
            ac.commit()
            ac.close()

            oc = sqlite3.connect(str(outlook_db))
            oc.executescript(f"""
                CREATE TABLE Mail (
                    Record_RecordID INTEGER PRIMARY KEY,
                    Message_SenderAddressList TEXT,
                    Message_NormalizedSubject TEXT,
                    Message_Preview TEXT,
                    Message_TimeReceived INTEGER
                );
                INSERT INTO Mail VALUES (10, 'alerts@hdfcbank.net', 'Paid Rs. 2,500.00 for Airtel Fiber Acct 9876543210', '', {ts_epoch});
                INSERT INTO Mail VALUES (11, 'billing@kotak.com', 'KME invoice paid Rs. 8,000.00 Ref 11223344', 'Muscle Engineer order', {ts_epoch + 60});
            """)
            oc.commit()
            oc.close()

            receipts = fetch_recent_email_receipts(
                apple_mail_path=apple_db,
                outlook_db_path=outlook_db,
            )
            # Duplicate from Outlook is deduplicated against Apple Mail; KME receipt from Outlook retained & quarantined
            self.assertEqual(len(receipts), 2)
            outlook_rec = next(r for r in receipts if r.source_store == "OUTLOOK")
            self.assertEqual(outlook_rec.account_tag, "BUSINESS_ME")
            self.assertTrue(outlook_rec.quarantined)
            self.assertNotIn("11223344", outlook_rec.subject)
            self.assertIn("11**44", outlook_rec.subject)

    def test_three_tier_quarantine_model_and_untagged_reconciler_defense(self) -> None:
        """Three-Tier Quarantine: Model enforces quarantined=True and Reconciler blocks untagged ME/VQ bleed."""
        now = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
        auto_quarantined = EmailReceipt(
            receipt_id="mail:auto:1",
            sender="billing@kotak.com",
            subject="Payment receipt Rs. 5,000.00",
            amount=Decimal("5000.00"),
            timestamp_utc=now,
            proof_snippet="[billing@kotak.com] Paid",
            dedup_hash="h_auto_1",
            account_tag="BUSINESS_ME",
        )
        self.assertTrue(auto_quarantined.quarantined)

        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = PersistentLedger(Path(tmp_dir) / "ledger.json")
            item = LifeOpsItem(
                item_id="personal_lic_01",
                title="LIC Term Insurance Premium",
                category=LifeOpsCategory.INSURANCE,
                amount=Decimal("5000.00"),
                late_fee=Decimal("0.00"),
                total_payable=Decimal("5000.00"),
                due_date=now + timedelta(days=5),
            )
            ledger.save([item], GamifiedLedgerStats(), {})

            # Simulate untagged business receipt via model_construct
            untagged_me = EmailReceipt.model_construct(
                receipt_id="mail:sneak:1",
                sender="billing@muscleengineer.com",
                recipient=None,
                subject="Payment receipt Rs. 5,000.00 for LIC vendor",
                amount=Decimal("5000.00"),
                timestamp_utc=now,
                proof_snippet="KME order",
                source_store="APPLE_MAIL",
                dedup_hash="h_sneak_1",
                account_tag="PERSONAL",
                quarantined=False,
            )
            vq_sms = {
                "rowid": 99,
                "text": "Paid Rs. 5000.00 for Vanquish Nutrition consignment LIC",
                "sender": "HDFCBK",
                "timestamp_utc": now,
            }

            res = LifeOpsReconciler(ledger).run_reconciliation(
                mock_messages=[vq_sms],
                mock_emails=[untagged_me],
                now_utc=now,
            )
            self.assertEqual(len(res["auto_settled"]), 0)
            items_after, _, _ = ledger.load()
            self.assertEqual(items_after[0].status, EscalationStatus.PENDING)

    def test_reconciler_blocks_email_reversal_and_escalates_email_nach_bounce(self) -> None:
        """Reconciler Email Guard: Reversal emails never settle; NACH bounce emails escalate to BOSS FIGHT."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = PersistentLedger(Path(tmp_dir) / "ledger.json")
            now = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
            power_item = LifeOpsItem(
                item_id="tpddl_01",
                title="Tata Power Electricity Bill",
                category=LifeOpsCategory.HOME_UTILITY,
                amount=Decimal("4500.00"),
                late_fee=Decimal("0.00"),
                total_payable=Decimal("4500.00"),
                due_date=now + timedelta(days=3),
            )
            emi_item = LifeOpsItem(
                item_id="emi_01",
                title="HDFC Home Loan EMI",
                category=LifeOpsCategory.EMI_RECURRING,
                amount=Decimal("45000.00"),
                late_fee=Decimal("0.00"),
                total_payable=Decimal("45000.00"),
                due_date=now + timedelta(days=3),
            )
            ledger.save([power_item, emi_item], GamifiedLedgerStats(), {})

            reversal_email = EmailReceipt(
                receipt_id="mail:rev:1",
                sender="alerts@hdfcbank.net",
                subject="Payment failed and reversed Rs. 4,500.00 to Tata Power",
                amount=Decimal("4500.00"),
                timestamp_utc=now,
                proof_snippet="[alerts@hdfcbank.net] Payment reversed",
                dedup_hash="h_rev_1",
            )
            nach_email = EmailReceipt(
                receipt_id="mail:nach:1",
                sender="alerts@hdfcbank.net",
                subject="NACH auto-debit of Rs. 45,000.00 for HDFC Home Loan bounced",
                amount=Decimal("45000.00"),
                timestamp_utc=now,
                proof_snippet="[alerts@hdfcbank.net] NACH bounced",
                dedup_hash="h_nach_1",
            )

            res = LifeOpsReconciler(ledger).run_reconciliation(
                mock_messages=[],
                mock_emails=[reversal_email, nach_email],
                now_utc=now,
            )
            self.assertEqual(len(res["auto_settled"]), 0)
            self.assertEqual(len(res["boss_fight_escalations"]), 1)
            self.assertEqual(res["boss_fight_escalations"][0].item_id, "emi_01")
            self.assertEqual(res["boss_fight_escalations"][0].status, EscalationStatus.EXPIRED)

    def test_reconciler_15min_quarantine_blocks_sms_followed_by_reversal(self) -> None:
        """Reconciler 15-Min Quarantine: Debit SMS followed within 15 mins by reversal SMS does not settle."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = PersistentLedger(Path(tmp_dir) / "ledger.json")
            now = datetime(2026, 11, 29, 10, 10, tzinfo=timezone.utc)
            item = LifeOpsItem(
                item_id="tpddl_quarantine",
                title="TPDDL Electricity Bill",
                category=LifeOpsCategory.HOME_UTILITY,
                amount=Decimal("1320.00"),
                late_fee=Decimal("0.00"),
                total_payable=Decimal("1320.00"),
                due_date=now + timedelta(days=2),
            )
            ledger.save([item], GamifiedLedgerStats(), {})

            mock_msgs = [
                {
                    "rowid": 1,
                    "text": "Sent Rs.1320.00 from HDFC Bank To TPDDL Electricity Bill",
                    "sender": "HDFCBK",
                    "timestamp_utc": now - timedelta(minutes=10),
                },
                {
                    "rowid": 2,
                    "text": "UPI payment of Rs.1320.00 failed and reversed to your account",
                    "sender": "HDFCBK",
                    "timestamp_utc": now - timedelta(minutes=2),
                },
            ]
            res = LifeOpsReconciler(ledger).run_reconciliation(mock_messages=mock_msgs, mock_emails=[], now_utc=now)
            self.assertEqual(len(res["auto_settled"]), 0)
            items_after, _, _ = ledger.load()
            self.assertEqual(items_after[0].status, EscalationStatus.PENDING)

    def test_engine_fda_denied_zero_bleed_never_calls_metascuba(self) -> None:
        """Zero-Bleed FDA Gate: FDA denied routes strictly via LifeOpsNotifier and never calls MetaScuba."""
        from services.life_ops.life_ops_engine import check_chat_db_fda_probe

        with patch("production.metascuba_alert.dispatch_metascuba_alert") as mock_metascuba, \
             patch("services.life_ops.life_ops_notifier.LifeOpsNotifier.send_tuli_self_dm_failover", return_value=True) as mock_dm:
            code, msg = check_chat_db_fda_probe(simulate_denied=True)
            self.assertEqual(code, 2)
            self.assertIn("CRITICAL TCC BREACH", msg)
            mock_metascuba.assert_not_called()
            mock_dm.assert_called_once()

            cli_code = engine_main(["--verify-fda", "--simulate-fda-denied"])
            self.assertEqual(cli_code, 2)
            mock_metascuba.assert_not_called()

    def test_notebook_sync_zero_bleed_and_offline_fallback_and_verify_lineage(self) -> None:
        """5th Pipe Hardening: Refuses MetaScuba target, falls back offline on transport error, fails closed on degraded lineage."""
        from services.life_ops.notebook_sync import sync_notebook

        repo_root = Path(__file__).resolve().parent.parent.parent
        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_rb = Path(tmp_dir) / "life_ops_master_runbook_sre_architecture.md"
            temp_rb.write_text("# Runbook\n---\n## 1. Overview\nTest\n", encoding="utf-8")

            # 1. Zero-bleed MetaScuba refusal
            with self.assertRaises(PermissionError):
                sync_notebook(repo_root=repo_root, runbook_path=temp_rb, target_channel="C0CBC1TMQM7")
            with self.assertRaises(PermissionError):
                sync_notebook(repo_root=repo_root, runbook_path=temp_rb, target_channel="#meta-scuba-alerts")

            # 2. Offline fallback on failing remote_transport under allow_offline=True
            sent_slack: list[dict] = []

            def mock_slack(req: Any, timeout: float) -> Tuple[int, str]:
                sent_slack.append(json.loads(req.data.decode("utf-8")))
                return 200, json.dumps({"ok": True, "ts": "1795952000.000300"})

            def failing_transport(req: urllib.request.Request, timeout: float) -> Tuple[int, str]:
                return 503, "Service Unavailable"

            code_fb, receipt_fb = sync_notebook(
                repo_root=repo_root,
                runbook_path=temp_rb,
                allow_offline=True,
                require_remote=False,
                remote_transport=failing_transport,
                slack_transport=mock_slack,
            )
            self.assertEqual(code_fb, 0)
            self.assertEqual(receipt_fb["status"], "LOCAL_STAMPED_READY")
            self.assertEqual(len(sent_slack), 1)
            self.assertEqual(sent_slack[0]["channel"], "C0CMQFZNE4W")

            # 3. Fail-closed on degraded lineage under require_lineage=True
            with patch(
                "services.life_ops.notebook_sync.verify_complete_data_lineage",
                return_value=(False, {"chat_db_tcc": 0}),
            ):
                code_lin, receipt_lin = sync_notebook(
                    repo_root=repo_root,
                    runbook_path=temp_rb,
                    allow_offline=True,
                    require_lineage=True,
                )
                self.assertEqual(code_lin, 2)
                self.assertEqual(receipt_lin["status"], "LINEAGE_DEGRADED_FAIL_CLOSED")

    def test_notebook_sync_fail_closed_without_token_and_succeeds_with_token(self) -> None:
        """Eliminates mock-token fallback: non-test runtime without token fails closed; valid token sends Bearer."""
        from services.life_ops.notebook_sync import sync_notebook

        repo_root = Path(__file__).resolve().parent.parent.parent
        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_rb = Path(tmp_dir) / "life_ops_master_runbook_sre_architecture.md"
            temp_rb.write_text("# Runbook\n---\n## 1. Overview\nToken validation test\n", encoding="utf-8")

            with (
                patch("services.life_ops.notebook_sync.load_env_file"),
                patch.dict(
                    os.environ,
                    {"LIFEOPS_NOTEBOOK_TOKEN": "", "NOTEBOOKLM_TOKEN": "", "GDRIVE_API_KEY": ""},
                    clear=False,
                ),
                patch("services.life_ops.notebook_sync.urllib.request.urlopen") as mock_urlopen,
            ):
                code_missing, receipt_missing = sync_notebook(
                    repo_root=repo_root,
                    runbook_path=temp_rb,
                    allow_offline=False,
                    require_remote=False,
                )
                self.assertEqual(code_missing, 2)
                self.assertEqual(receipt_missing["status"], "MISSING_CREDENTIALS_FAIL_CLOSED")
                mock_urlopen.assert_not_called()

            captured_headers: list[dict[str, str]] = []

            class _FakeResp:
                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

                def getcode(self) -> int:
                    return 200

            def fake_urlopen(req: urllib.request.Request, timeout: float = 10.0):
                captured_headers.append({k.lower(): v for k, v in req.header_items()})
                return _FakeResp()

            with (
                patch("services.life_ops.notebook_sync.load_env_file"),
                patch.dict(
                    os.environ,
                    {"LIFEOPS_NOTEBOOK_TOKEN": "valid-test-token", "NOTEBOOKLM_TOKEN": "", "GDRIVE_API_KEY": ""},
                    clear=False,
                ),
                patch("services.life_ops.notebook_sync.urllib.request.urlopen", side_effect=fake_urlopen),
            ):
                code_ok, receipt_ok = sync_notebook(
                    repo_root=repo_root,
                    runbook_path=temp_rb,
                    allow_offline=False,
                    require_remote=True,
                    slack_transport=lambda req, timeout: (200, '{"ok": true}'),
                )
                self.assertEqual(code_ok, 0)
                self.assertEqual(receipt_ok["status"], "REMOTE_SYNC_CONFIRMED")
                self.assertEqual(len(captured_headers), 1)
                self.assertEqual(captured_headers[0].get("authorization"), "Bearer valid-test-token")



def test_life_ops_headless_cdp_bootstrap() -> None:
    from services.life_ops.cdp_bootstrap import ensure_headless_cdp

    captured = []
    ensure_headless_cdp(port=9222, runner=lambda cmd: captured.append(cmd))
    assert captured == [[
        "open",
        "-a",
        "Google Chrome",
        "--args",
        "--headless",
        "--remote-debugging-port=9222",
        "--user-data-dir=.citc/cdp_life_ops",
    ]]


def test_life_ops_pulse_flag_exits_zero_on_overdue_item(tmp_path: Path) -> None:
    """In --pulse daemon mode, overdue items log POLICY_BREACH but exit 0 for launchd."""
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from services.life_ops.life_ops_engine import main as life_ops_main
    from services.life_ops.models import EscalationStatus, LifeOpsCategory, LifeOpsItem

    items_file = tmp_path / "items.json"
    overdue_item = LifeOpsItem(
        item_id="test_overdue_01",
        title="Overdue Utility",
        category=LifeOpsCategory.HOME_UTILITY,
        due_date=datetime.now(timezone.utc) - timedelta(days=2),
        amount=Decimal("100.00"),
        late_fee=Decimal("0.00"),
        total_payable=Decimal("100.00"),
        status=EscalationStatus.PENDING,
    )
    items_file.write_text(json.dumps([overdue_item.model_dump(mode="json")]), encoding="utf-8")

    ledger_path = tmp_path / "ledger.json"
    with (
        patch("services.life_ops.life_ops_engine.PersistentLedger") as mock_ledger_cls,
        patch("services.life_ops.life_ops_engine.LifeOpsNotifier") as mock_notifier_cls,
    ):
        from services.life_ops.life_ops_valves import PersistentLedger
        mock_ledger_cls.return_value = PersistentLedger(ledger_path=ledger_path)
        mock_notifier_cls.return_value.dispatch_blocks.return_value = True
        rc_cli = life_ops_main(["--items-file", str(items_file), "--repo-root", str(tmp_path)])
        assert rc_cli == 1
        rc_pulse = life_ops_main(["--items-file", str(items_file), "--repo-root", str(tmp_path), "--pulse"])
        assert rc_pulse == 0


def test_life_ops_slo_json_pass_exit_0_and_breach_fail_closed_exit_1(tmp_path: Path) -> None:
    """Enforces services/life_ops/slo.json via process_escalations and engine main."""
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from services.life_ops.life_ops_engine import main as life_ops_main, process_escalations
    from services.life_ops.life_ops_valves import PersistentLedger
    from services.life_ops.models import EscalationStatus, LifeOpsCategory, LifeOpsItem
    from services.life_ops.slo_budget import (
        LifeOpsSLOBudgetEnforcer,
        SLOBudgetExceededError,
        load_slo_spec,
    )

    spec = load_slo_spec()
    assert spec.service == "life_ops"
    assert len(spec.slo_targets) == 3

    now = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
    healthy_item = LifeOpsItem(
        item_id="slo_healthy_01",
        title="Healthy Policy",
        category=LifeOpsCategory.INSURANCE,
        due_date=now + timedelta(days=20),
        amount=Decimal("5000.00"),
        late_fee=Decimal("0.00"),
        total_payable=Decimal("5000.00"),
        status=EscalationStatus.PENDING,
    )

    # 1. Pass path -> Exit 0 and compliant report
    enforcer_ok = LifeOpsSLOBudgetEnforcer(spec=spec)
    code_ok, _ = process_escalations([healthy_item], current_time=now, slo_enforcer=enforcer_ok)
    assert code_ok == 0
    report_ok = enforcer_ok.enforce(fail_on_breach=True)
    assert report_ok.compliant is True
    assert report_ok.exit_code == 0

    # 2. Breach path via process_escalations -> Exit 1 fail-closed
    enforcer_bad = LifeOpsSLOBudgetEnforcer(spec=spec)
    enforcer_bad.record_fsm_transition(False)
    code_bad, _ = process_escalations([healthy_item], current_time=now, slo_enforcer=enforcer_bad)
    assert code_bad == 1
    try:
        enforcer_bad.enforce(fail_on_breach=True)
        raise AssertionError("Expected SLOBudgetExceededError on FSM SLO breach")
    except SLOBudgetExceededError as exc:
        assert exc.exit_code == 1
        assert "policy_fsm_integrity_ratio" in exc.report.breached_slos

    # 3. CLI main emits slo_report and exits 0 on healthy items, 1 on SLO breach
    items_file = tmp_path / "healthy_items.json"
    items_file.write_text(json.dumps([healthy_item.model_dump(mode="json")]), encoding="utf-8")
    ledger_path = tmp_path / "ledger.json"
    with (
        patch("services.life_ops.life_ops_engine.PersistentLedger") as mock_ledger_cls,
        patch("services.life_ops.life_ops_engine.LifeOpsNotifier") as mock_notifier_cls,
    ):
        mock_ledger_cls.return_value = PersistentLedger(ledger_path=ledger_path)
        mock_notifier_cls.return_value.dispatch_blocks.return_value = True
        assert life_ops_main(["--items-file", str(items_file), "--repo-root", str(tmp_path), "--now", now.isoformat()]) == 0

        breached_enforcer = LifeOpsSLOBudgetEnforcer(spec=spec)
        breached_enforcer.record_schema_compliance(False)
        with patch("services.life_ops.life_ops_engine.LifeOpsSLOBudgetEnforcer", return_value=breached_enforcer):
            assert life_ops_main(["--items-file", str(items_file), "--repo-root", str(tmp_path), "--now", now.isoformat()]) == 1
            assert life_ops_main(["--items-file", str(items_file), "--repo-root", str(tmp_path), "--now", now.isoformat(), "--pulse"]) == 1
