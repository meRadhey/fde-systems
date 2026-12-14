#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for services/vqlake/whatsapp_daemon.py."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import urllib.error
from services.vqlake.circuit_breaker import CircuitOpenError, OutboundCircuitBreaker
from services.vqlake.whatsapp_daemon import (
    mask_phone,
    ChromeWhatsAppExtractor,
    DaemonState,
    SlackOrderDispatcher,
    SlackThreadWatchdog,
    WhatsAppNormalizer,
    poll_and_dispatch,
)
from services.vqlake.models import CustomerProfile, OrderLineItemRecord, WhatsAppOrderRecord
from services.vqlake.ssot_store import SSOTStore


class TestWhatsAppNormalizer(unittest.TestCase):

    def test_is_order_detection(self):
        # Real-world order snippet
        raw = "Aritra Midya Oasis residency Bankura Sadar Pin-722101 pH.no 8016182872 Goldbond Testo 500mg 4500 Total 6650 zapp"
        self.assertTrue(WhatsAppNormalizer.is_order(raw))

        # Order starting with Order
        raw_order = "Order Dhiraj kumar 8826847727 Address: K-29 B Krishan Vihar Troikka 10pc x 350=3500 zapp"
        self.assertTrue(WhatsAppNormalizer.is_order(raw_order))

        # Chatter / Non-order
        self.assertFalse(WhatsAppNormalizer.is_order("Good morning sabhi ko!"))
        self.assertFalse(WhatsAppNormalizer.is_order("Tracking number kab aayega?"))
        self.assertFalse(WhatsAppNormalizer.is_order("Theek hai bhai done"))

        # Bot broadcasts
        self.assertFalse(WhatsAppNormalizer.is_order("✅ [ORDER ENRICHED & LOCKED] Customer: Ramesh"))
        self.assertFalse(WhatsAppNormalizer.is_order("🚨 VQ WhatsApp WatchDog offline"))

    def test_normalize_raw_untriggered_order(self):
        raw = "Aritra Midya Oasis residency flat no G3 Natun choti Bankura Sadar Pin-722101 West Bengal pH.no/WP- 8016182872 Aritramidya20@Gmail.com Goldbond Testo 500mg 4500 CLENBUTEROL 40mcg 1600 Courier 350 Total 6650 zapp"
        norm = WhatsAppNormalizer.normalize(raw)
        lines = norm.splitlines()

        self.assertEqual(lines[0], "Order")
        self.assertEqual(lines[1], "Aritra Midya")
        self.assertEqual(lines[2], "8016182872")
        self.assertIn("Aritramidya20@Gmail.com", lines)
        self.assertTrue(any("722101" in l for l in lines))
        self.assertTrue(any("Total" in l for l in lines))

    def test_normalize_preformatted_order(self):
        raw = (
            "Order\n"
            "Dhiraj kumar\n"
            "8826847727\n"
            "K-29 B Krishan Vihar, New Delhi 110086\n"
            "Troikka 10pc x 350=3500\n"
            "zapp\n"
            "Porter Send Prepaid"
        )
        norm = WhatsAppNormalizer.normalize(raw)
        self.assertTrue(norm.startswith("Order"))
        self.assertIn("8826847727", norm)
        self.assertIn("Troikka 10pc x 350=3500", norm)

    def test_normalize_cod_advance_order(self):
        raw = (
            "Order MR. JOBIN 6238351658 Near Newman College Road, Kochi-Ernakulam Main Road, "
            "Ernakulam District, Kerala 686662 Landmark: Near Koothattukulam Town Center "
            "Napro. 25 PC 5000 After discount 4500 2000 CASH ON DELIVERY 2500 advance . received "
            "YOUR ORDER IS CONFIRMED"
        )
        norm = WhatsAppNormalizer.normalize(raw)
        lines = norm.splitlines()

        self.assertEqual(lines[0], "Order")
        self.assertIn("MR. JOBIN", lines[1])
        self.assertEqual(lines[2], "6238351658")
        self.assertTrue(any("686662" in l for l in lines))
        self.assertIn("Napro 25pc x 180 = 4500", lines)
        self.assertIn("Total 4500", lines)
        self.assertIn("COD", lines)
        self.assertIn("2000 cash on delivery", lines)
        self.assertIn("2500 advance received", lines)
        self.assertIn("Paid to: PayZapp", lines)
        self.assertIn("Trackon COD", lines)

    def test_normalize_and_record_vanquiish_order(self):
        raw = (
            "Order\n"
            "VishalDewan\n"
            "8860540793\n"
            "RaniBagh, Rishi Nagar, PitamPura 110036 Pump inject - Vanquiish\n"
            "1 box 900\n"
            "pending\n"
            "prepaid\n"
            "Paid to: PayZapp"
        )
        norm, profile, missing = WhatsAppNormalizer.enrich_and_normalize(raw, sender="Vishal Tuli")
        self.assertEqual(len(missing), 0)
        self.assertIn("VishalDewan", norm)
        self.assertIn("8860540793", norm)
        self.assertIn("RaniBagh, Rishi Nagar, PitamPura 110036", norm)
        self.assertIn("Pump inject - Vanquiish", norm)
        self.assertIn("1 box 900", norm)
        self.assertIn("Paid to: PayZapp", norm)

        order_rec = WhatsAppNormalizer.to_order_record(
            order_id="ord_vd_001",
            raw_text=raw,
            normalized_text=norm,
            sender="Vishal Tuli",
            time_str="12:05 am",
        )
        self.assertIsNotNone(order_rec)
        self.assertEqual(order_rec.customer_name, "VishalDewan")
        self.assertEqual(order_rec.phone, "8860540793")
        self.assertEqual(order_rec.pincode, "110036")
        self.assertEqual(order_rec.goods_amount_paisa, 90000)
        self.assertEqual(order_rec.total_amount_paisa, 90000)
        self.assertEqual(order_rec.payment_mode, "PREPAID")
        self.assertEqual(order_rec.paid_to, "PayZapp")
        self.assertEqual(len(order_rec.line_items), 1)
        self.assertEqual(order_rec.line_items[0].quantity, 1)
        self.assertEqual(order_rec.line_items[0].amount_paisa, 90000)

        # Build blocks and verify interactive action buttons for Zoho and Reconciliation
        blocks = SlackOrderDispatcher.build_order_blocks(order_rec)
        action_block = next((b for b in blocks if b.get("type") == "actions"), None)
        self.assertIsNotNone(action_block)
        action_ids = [btn.get("action_id") for btn in action_block.get("elements", [])]
        self.assertIn("order_generate_zoho", action_ids)
        self.assertIn("order_reconcile_bank", action_ids)


class TestSlackOrderDispatcher(unittest.TestCase):

    def test_dispatch_token_channel_isolation(self):
        # Channel Invariant:
        # C0AD21EQZQB (#business-talks-only) MUST use VQ Orders WatchDog (RANCHO/SLACK_BOT_TOKEN)
        # C0CBC1TMQM7 (#meta-scuba-ui-watchdog) MUST use Meta Scuba WatchDog (META_SCUBA_SLACK_BOT_TOKEN)
        env = {
            "META_SCUBA_SLACK_BOT_TOKEN": "mock_scuba_bot_token",
            "SLACK_BOT_TOKEN": "mock_vq_orders_token",
            "RANCHO_SLACK_BOT_TOKEN": "mock_vq_orders_token",
        }
        with patch.dict(os.environ, env, clear=True):
            # 1. Default / business-talks-only channel
            token_bt, type_bt = SlackOrderDispatcher.get_dispatch_token(channel="C0AD21EQZQB")
            self.assertEqual(token_bt, "mock_vq_orders_token")
            self.assertEqual(type_bt, "BOT")

            # 2. Meta Scuba channel
            token_scuba, type_scuba = SlackOrderDispatcher.get_dispatch_token(channel="C0CBC1TMQM7")
            self.assertEqual(token_scuba, "mock_scuba_bot_token")
            self.assertEqual(type_scuba, "BOT")

    def test_build_order_blocks_structure(self):
        order = WhatsAppOrderRecord(
            order_id="ord_d2c_001",
            sender="Jobin",
            timestamp_str="10:30 am",
            raw_text="Jobin 6238351658 Kerala 686662 Napro 25pc 4500 Total 4500 Trackon",
            normalized_text="Order MR. JOBIN 6238351658",
            customer_name="MR. JOBIN",
            phone="6238351658",
            address="Near Newman College Road, Kochi-Ernakulam Main Road, Kerala",
            pincode="686662",
            goods_amount_paisa=450000,
            courier_amount_paisa=0,
            total_amount_paisa=450000,
            payment_mode="COD",
            advance_amount_paisa=250000,
            paid_to="PayZapp",
            courier_type="Trackon COD",
            line_items=[
                OrderLineItemRecord(
                    name="Napro 25pc",
                    quantity=25,
                    rate_paisa=18000,
                    amount_paisa=450000,
                )
            ],
            status="INGESTED",
        )

        blocks = SlackOrderDispatcher.build_order_blocks(order, channel="C0AD21EQZQB")
        self.assertIsInstance(blocks, list)
        self.assertGreaterEqual(len(blocks), 5)

        # 1. Header block
        header = blocks[0]
        self.assertEqual(header["type"], "header")
        self.assertIn("MR. JOBIN", header["text"]["text"])

        # 2. Section block with fields
        fields_section = blocks[1]
        self.assertEqual(fields_section["type"], "section")
        field_texts = [f["text"] for f in fields_section["fields"]]
        self.assertTrue(any("MR. JOBIN" in t for t in field_texts))
        self.assertTrue(any("6238351658" in t for t in field_texts))
        self.assertTrue(any("₹4,500.00" in t for t in field_texts))
        self.assertTrue(any("Trackon COD" in t for t in field_texts))

        # 3. Actions block with 3 buttons
        action_blocks = [b for b in blocks if b["type"] == "actions"]
        self.assertEqual(len(action_blocks), 1)
        buttons = action_blocks[0]["elements"]
        self.assertEqual(len(buttons), 3)

        action_ids = [btn["action_id"] for btn in buttons]
        self.assertIn("order_generate_zoho", action_ids)
        self.assertIn("order_reconcile_bank", action_ids)
        self.assertIn("order_flag_held", action_ids)

        # Action values must be valid JSON with order_id and action
        for btn in buttons:
            payload = json.loads(btn["value"])
            self.assertEqual(payload["order_id"], "ord_d2c_001")
            self.assertIn(payload["action"], ["create_invoice", "reconcile", "hold"])

    def test_build_order_blocks_math_tamper_invariant(self):
        from pydantic import ValidationError
        # Tampered order where goods + courier != total
        with self.assertRaises(ValidationError) as ctx:
            WhatsAppOrderRecord(
                order_id="ord_tamper_001",
                raw_text="Tamper Test",
                normalized_text="Tamper Test",
                customer_name="Tamper User",
                phone="9876543210",
                address="Delhi",
                goods_amount_paisa=400000,
                courier_amount_paisa=10000,
                total_amount_paisa=500000,  # Math drift! 4000 + 100 != 5000
                payment_mode="PREPAID",
                status="INGESTED",
            )
        self.assertIn("math mismatch", str(ctx.exception))

    @patch("urllib.request.urlopen")
    def test_post_order_with_blocks_payload(self, mock_urlopen):
        # Mock successful Slack post
        mock_resp = unittest.mock.MagicMock()
        mock_resp.read.return_value = json.dumps({"ok": True, "ts": "1795000001.000100"}).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        order = WhatsAppOrderRecord(
            order_id="ord_d2c_payload",
            raw_text="Payload Test",
            normalized_text="Payload Test",
            customer_name="Payload Customer",
            phone="9876543210",
            address="Mumbai",
            goods_amount_paisa=200000,
            courier_amount_paisa=0,
            total_amount_paisa=200000,
            payment_mode="PREPAID",
        )

        with patch.dict(os.environ, {"SLACK_BOT_TOKEN": "mock_test_token"}):
            success, ts = SlackOrderDispatcher.post_order(
                "Fallback plain text order",
                channel="C0AD21EQZQB",
                order_rec=order,
            )
            self.assertTrue(success)
            self.assertEqual(ts, "1795000001.000100")

            # Check that urllib request had both 'text' and 'blocks'
            call_args = mock_urlopen.call_args
            req = call_args[0][0]
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(body["text"], "Fallback plain text order")
            self.assertIn("blocks", body)
            self.assertIsInstance(body["blocks"], list)
            self.assertGreaterEqual(len(body["blocks"]), 5)


class TestDaemonState(unittest.TestCase):

    def test_state_idempotency(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "state.json"
            state = DaemonState(state_file=state_file)

            h1 = state.compute_hash("Order Test Phone 9876543210", time_str="10:00 am")
            h2 = state.compute_hash("Order Test Phone 9876543210", time_str="10:00 am")
            h3 = state.compute_hash("Order Different Phone 9876543210", time_str="10:01 am")

            self.assertEqual(h1, h2)
            self.assertNotEqual(h1, h3)

            self.assertFalse(state.is_seen(h1))
            state.mark_seen(h1)
            self.assertTrue(state.is_seen(h1))

            # Verify reload from disk
            reloaded = DaemonState(state_file=state_file)
            self.assertTrue(reloaded.is_seen(h1))
            self.assertFalse(reloaded.is_seen(h3))

    def test_atomic_state_persistence(self):
        """Pillar 9: Verifies crash-safe atomic persistence and clean reload."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "sub" / "daemon_state.json"
            state = DaemonState(state_file=state_file)
            state.mark_seen("hash_abc_123")
            
            self.assertTrue(state_file.exists())
            # State file should contain valid JSON
            data = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertIn("hash_abc_123", data["processed_hashes"])
            
            # Reload
            state2 = DaemonState(state_file=state_file)
            self.assertTrue(state2.is_seen("hash_abc_123"))




    def test_phone_pii_redaction_in_logs(self):
        """Pillar 19: Proves customer phone numbers never leak into log output."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "state.json"
            state = DaemonState(state_file=state_file)
            
            raw_order = (
                "Order\n"
                "Aritra Midya\n"
                "8016182872\n"
                "Bankura Sadar Pin-722101\n"
                "Goldbond Testo 500mg 4500\n"
                "Total 4500\n"
                "Paid to: PayZapp"
            )
            with patch.object(ChromeWhatsAppExtractor, "extract_messages") as mock_extract, \
                 patch.object(SlackOrderDispatcher, "post_order") as mock_post:
                mock_extract.return_value = [{
                    "text": raw_order,
                    "time": "9:51 pm",
                    "sender": "8016182872",
                }]
                mock_post.return_value = (True, "1795000001.000100")
                
                with self.assertLogs("vqlake_whatsapp_daemon", level="INFO") as log_ctx:
                    poll_and_dispatch(state, dry_run=False)
                
                joined_logs = "\n".join(log_ctx.output)
                # Raw phone must not appear
                self.assertNotIn("8016182872", joined_logs)
                # Masked phone must appear
                self.assertIn("******2872", joined_logs)

    def test_mask_phone_helper(self):
        """Pillar 19: Unit tests for pure stdlib mask_phone helper."""
        self.assertEqual(mask_phone("8016182872"), "******2872")
        self.assertEqual(mask_phone("+91 8016182872"), "******2872")
        self.assertEqual(mask_phone("12"), "******")
        self.assertEqual(mask_phone(""), "******")

class TestPollAndDispatch(unittest.TestCase):

    @patch.object(ChromeWhatsAppExtractor, "extract_messages")
    @patch.object(SlackOrderDispatcher, "post_order")
    def test_poll_and_dispatch_flow(self, mock_post, mock_extract):
        mock_extract.return_value = [
            {
                "source": "sidebar",
                "group": "Business talks only.",
                "time": "9:51 pm",
                "sender": "You",
                "text": "Aritra Midya Bankura Sadar Pin-722101 pH.no 8016182872 Goldbond Testo 500mg 4500 Total 6650 zapp",
            },
            {
                "source": "sidebar",
                "group": "Business talks only.",
                "time": "9:52 pm",
                "sender": "Operator",
                "text": "Theek hai bhai invoice bana do",  # chatter
            },
        ]
        mock_post.return_value = (True, "1795000000.000100")

        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "state.json"
            state = DaemonState(state_file=state_file)

            # First tick: 1 order dispatched
            dispatched = poll_and_dispatch(state, dry_run=False)
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(dispatched[0]["status"], "DISPATCHED")
            self.assertEqual(dispatched[0]["slack_ts"], "1795000000.000100")
            self.assertEqual(mock_post.call_count, 1)

            # Second tick: Idempotent (zero dispatched)
            dispatched_second = poll_and_dispatch(state, dry_run=False)
            self.assertEqual(len(dispatched_second), 0)
            self.assertEqual(mock_post.call_count, 1)

    @patch.object(ChromeWhatsAppExtractor, "extract_messages")
    @patch.object(SlackOrderDispatcher, "post_order")
    def test_poll_and_dispatch_with_ssot_store(self, mock_post, mock_extract):
        mock_extract.return_value = [
            {
                "source": "sidebar",
                "group": "Business talks only.",
                "time": "4:53 am",
                "sender": "Vishal Tuli",
                "text": (
                    "Order MR. JOBIN 6238351658 Near Newman College Road, Kochi-Ernakulam Main Road, "
                    "Ernakulam District, Kerala 686662 Landmark: Near Koothattukulam Town Center "
                    "Napro. 25 PC 5000 After discount 4500 2000 CASH ON DELIVERY 2500 advance . received"
                ),
            }
        ]
        mock_post.return_value = (True, "1795478019.346659")

        with tempfile.TemporaryDirectory() as tmpdir:
            from services.vqlake.ssot_store import SSOTStore

            state_file = Path(tmpdir) / "state.json"
            db_path = Path(tmpdir) / "ssot.db"
            state = DaemonState(state_file=state_file)
            store = SSOTStore(db_path=db_path)

            dispatched = poll_and_dispatch(state, store=store, dry_run=False)
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(dispatched[0]["status"], "DISPATCHED")

            # Check that order is written to SQLite SSOT with status POSTED_SLACK
            order_id = dispatched[0]["order_id"]
            saved = store.get_order(order_id)
            self.assertIsNotNone(saved)
            self.assertEqual(saved.customer_name, "MR. JOBIN")
            self.assertEqual(saved.status, "POSTED_SLACK")
            self.assertEqual(saved.slack_ts, "1795478019.346659")
            self.assertEqual(saved.advance_amount_paisa, 250000)
            self.assertEqual(saved.total_amount_paisa, 450000)


class TestCustomerEnrichment(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_ssot.db"
        self.store = SSOTStore(db_path=self.db_path)

        # Seed repeat customer profile
        prof = CustomerProfile(
            phone="9579064702",
            customer_name="Jalindre ransingh",
            aliases=["jalindre", "rutwik"],
            address="Flat. No: 101, Plot no 26, SNo 55/2, Sadguru apartment Sarasnagar, Maharashtra 414001",
            pincode="414001",
            email="rutwikithape7@gmail.com",
            preferred_carrier="DTDC COD",
            preferred_bank="HDFC OD",
            payment_mode="COD",
        )
        self.store.upsert_customer_profile(prof)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_extract_phone_with_spaces_and_prefixes(self):
        self.assertEqual(WhatsAppNormalizer.extract_phone("ROBIN R Mobile number 90371 40818"), "9037140818")
        self.assertEqual(WhatsAppNormalizer.extract_phone("Order +91-9579064702"), "9579064702")
        self.assertEqual(WhatsAppNormalizer.extract_phone("pH.no/WP- 8016182872"), "8016182872")

    def test_enrich_shorthand_repeat_customer_order(self):
        # Operator writes minimal shorthand: no phone, no address!
        raw = "Order Jalindre 2 Troikka 350=700 zapp"
        norm, matched_prof, missing = WhatsAppNormalizer.enrich_and_normalize(raw, store=self.store)

        self.assertIsNotNone(matched_prof)
        self.assertEqual(matched_prof.phone, "9579064702")
        self.assertEqual(len(missing), 0)

        lines = norm.splitlines()
        self.assertEqual(lines[0], "Order")
        self.assertEqual(lines[1], "Jalindre ransingh")
        self.assertEqual(lines[2], "9579064702")
        self.assertEqual(lines[3], "rutwikithape7@gmail.com")
        self.assertIn("Flat. No: 101", lines[4])
        self.assertTrue(any("Troikka" in l for l in lines))
        self.assertTrue(any("Paid to: PayZapp" in l for l in lines))
        self.assertTrue(any("DTDC COD" in l for l in lines))

    def test_incomplete_new_customer_clarification_prompt(self):
        # New customer with no address in SSOT
        raw = "Order NewGuy 9888877777 2 Troikka 350"
        norm, matched_prof, missing = WhatsAppNormalizer.enrich_and_normalize(raw, store=self.store)

        self.assertIsNone(matched_prof)
        self.assertIn("Shipping Address with Pincode", missing)

        prompt = WhatsAppNormalizer.format_clarification_prompt("Operator", "NewGuy", missing)
        self.assertIn("Incomplete Order", prompt)
        self.assertIn("Shipping Address with Pincode", prompt)


class TestSlackThreadWatchdog(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_ssot.db"
        self.store = SSOTStore(db_path=self.db_path)

        # Create customer profile and posted order
        prof = CustomerProfile(
            phone="9579064702",
            customer_name="Jalindre ransingh",
            address="Maharashtra 414001",
            preferred_bank="HDFC OD",
        )
        self.store.upsert_customer_profile(prof)

        item = OrderLineItemRecord(name="Goods", quantity=1, rate_paisa=50000, amount_paisa=50000)
        order = WhatsAppOrderRecord(
            order_id="ord_watchdog_01",
            customer_name="Jalindre ransingh",
            phone="9579064702",
            raw_text="Order Jalindre...",
            normalized_text="Order\nJalindre ransingh\n9579064702\nMaharashtra 414001\nGoods 1pc x 500 = 500\nTotal 500",
            address="Maharashtra 414001",
            goods_amount_paisa=50000,
            total_amount_paisa=50000,
            payment_mode="PREPAID",
            status="POSTED_SLACK",
            slack_ts="1795004856.000339",
            slack_channel="C0AD21EQZQB",
            line_items=[item],
        )
        self.store.save_order(order)

    def tearDown(self):
        self.tmpdir.cleanup()

    @patch.object(SlackThreadWatchdog, "_post_thread_reply")
    @patch("urllib.request.urlopen")
    def test_watchdog_auto_resolves_held_bank(self, mock_urlopen, mock_reply):
        # Mock replies from Cloud Run bot showing Zoho HELD
        mock_response = unittest.mock.MagicMock()
        mock_response.read.return_value = json.dumps({
            "ok": True,
            "messages": [
                {"text": "Order\nJalindre ransingh\n9579064702"},
                {"text": ":warning: Zoho HELD — order C0AD21EQZQB:1795004856.000339. Sawal: Bank kaun sa? Neeche ek button dabao."},
            ],
        }).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_response
        mock_reply.return_value = True

        resolved = SlackThreadWatchdog.check_and_resolve_threads(
            self.store,
            channel="C0AD21EQZQB",
            slack_token="mock_fake_token",
        )
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["status"], "RESOLVED_HELD_BANK")
        self.assertEqual(resolved[0]["reply"], "paid_to: HDFC OD")
        mock_reply.assert_called_once_with("C0AD21EQZQB", "1795004856.000339", "paid_to: HDFC OD", "mock_fake_token")


    def test_abdulla_dot_thousands_and_split_balance_no_held(self):
        """Proves 9.500/- dot-thousands and 14500 - 5000 = 9500 BALANCE normalize cleanly without HELD."""
        raw = (
            "Abdulla\n"
            "9373892042\n"
            "abdulla14110@gmail.com\n"
            "A & block:, D-1, AKURDI INDUSTRIAL ESTATE,\n"
            "Plot number: 3B+3 part /32, MIDC, Chinchwad,\n"
            "Pimpri-Chinchwad,\n"
            "Maharashtra 411019.\n\n"
            "Troikka 20 PC 14500 - 5000 = 9500\n"
            "9.500/- BALANCE\n\n"
            "Sending 20 pcs\n"
            "TRACKON Prepaid\n"
            "Your order is confirmed"
        )
        norm = WhatsAppNormalizer.normalize(raw)
        self.assertIn("Troikka 20pc x 725 = 14500", norm)
        self.assertIn("Total 14500", norm)
        self.assertIn("5000 advance received", norm)
        self.assertIn("9500 balance", norm)
        self.assertIn("TRACKON", norm)


if __name__ == "__main__":
    unittest.main()


class TestVQLakeCircuitBreakerIntegration(unittest.TestCase):

    def test_outbound_circuit_breaker_fast_fail(self):
        """Pillar 13: Verifies open-circuit fast-fail without network hanging."""
        cb = OutboundCircuitBreaker("test_vqlake_cb", failure_threshold=2, cooldown_seconds=10.0)
        
        def fail():
            raise urllib.error.URLError("Upstream service unavailable")
            
        with self.assertRaises(urllib.error.URLError):
            cb.execute(fail)
        with self.assertRaises(urllib.error.URLError):
            cb.execute(fail)
            
        # Circuit is now OPEN -> Next call must raise CircuitOpenError immediately
        self.assertEqual(cb.state, "OPEN")
        with self.assertRaises(CircuitOpenError):
            cb.execute(fail)

    def test_launchd_service_helpers(self) -> None:
        from services.vqlake.whatsapp_daemon import check_launchd_status
        status = check_launchd_status()
        self.assertIn("installed", status)
        self.assertIn("running", status)
        self.assertIn("interval_sec", status)
        self.assertEqual(status["interval_sec"], 60)


class TestLiveZohoCreatorAndVacuumWiring(unittest.TestCase):
    """Tests live ZohoInvoiceEngine creator wiring and fail-closed vacuum drift handling."""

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
        self.db_path = Path(self.tmpdir.name) / "test_ssot.db"
        self.store = SSOTStore(db_path=self.db_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_whatsapp_daemon_instantiates_zoho_invoice_engine_with_live_creator(self) -> None:
        """Positive (Exit 0): build_live_zoho_invoice_engine attaches a live callable creator (never None)."""
        from services.vqlake.whatsapp_daemon import build_live_zoho_invoice_engine

        secrets = {"ZOHO_ACCESS_TOKEN": "1000.live_test_token"}
        engine = build_live_zoho_invoice_engine(
            store=self.store,
            repo_root=self.repo_root,
            secret_getter=lambda k: secrets.get(k, ""),
        )
        self.assertIsNotNone(engine.zoho_invoice_creator)
        self.assertTrue(callable(engine.zoho_invoice_creator))
        self.assertEqual(engine.organization_id, "60080222917")

    def test_periodic_maintenance_tick_uses_live_zoho_creator_and_fails_closed_when_missing(self) -> None:
        """Negative (Exit 1): Missing Zoho token/org fails closed and triggers vacuum_health_gate."""
        from services.vqlake.whatsapp_daemon import run_periodic_maintenance_tick

        (self.repo_root / ".agents" / "zoho_config.json").unlink()
        with patch("services.vqlake.whatsapp_daemon.SlackThreadWatchdog.check_and_resolve_threads", return_value=[]), \
             patch("services.vqlake.whatsapp_daemon.sync_invoices_from_slack", return_value=0), \
             patch("services.vqlake.whatsapp_daemon.run_reconciliation_cycle", return_value={}), \
             patch("services.vqlake.whatsapp_daemon.evaluate_vacuum_health_gate") as mock_gate:
            mock_gate.return_value = unittest.mock.MagicMock(exit_code=1, status="UNHEALTHY_HEAL_DISPATCHED")
            res = run_periodic_maintenance_tick(
                store=self.store,
                channel="C0AD21EQZQB",
                repo_root=self.repo_root,
                secret_getter=lambda _k: "",
                dry_run=True,
            )

        self.assertEqual(res["exit_code"], 1)
        mock_gate.assert_called_once()


class TestCanonicalOrderIngressGate(unittest.TestCase):
    """Strict Pydantic V2 (extra='forbid') canonicalize() + JSON receipt tests."""

    def test_extra_forbid_rejects_unknown_fields(self) -> None:
        from pydantic import ValidationError
        from services.vqlake.whatsapp_daemon import CanonicalOrder

        with self.assertRaises(ValidationError):
            CanonicalOrder(
                customer_name="Test",
                phone="9999999999",
                address="Addr",
                total_amount=1000,
                payment_mode="COD",
                unknown_prose_field="should fail",
            )

    def test_canonicalize_mr_jobin_discount_and_split_cod(self) -> None:
        from services.vqlake.whatsapp_daemon import WhatsAppNormalizer

        raw = (
            "MR. JOBIN\n6238351658\n"
            "Near Newman College Road, Ernakulam District, Kerala 686662\n"
            "Napro.  25 PC 5000 \nAfter discount 4500\n"
            "2000 advance . received \n2500 CASH ON DELIVERY\n"
            "YOUR ORDER IS CONFIRMED"
        )
        receipt = WhatsAppNormalizer.canonicalize(raw)
        self.assertEqual(receipt.customer_name, "MR. JOBIN")
        self.assertEqual(receipt.phone, "6238351658")
        self.assertEqual(receipt.pincode, "686662")
        self.assertEqual(receipt.total_amount, 4500)
        self.assertEqual(receipt.advance_paid, 2000)
        self.assertEqual(receipt.balance_due, 2500)
        self.assertEqual(receipt.payment_mode, "COD")
        parsed = json.loads(receipt.model_dump_json())
        self.assertEqual(parsed["total_amount"], 4500)

    def test_canonicalize_abdulla_khata_previous_pending_and_courier(self) -> None:
        from services.vqlake.whatsapp_daemon import WhatsAppNormalizer

        raw = (
            "Abdulla\n9373892042\nabdulla14110@gmail.com\n"
            "A & block:, D-1, AKURDI INDUSTRIAL ESTATE, Maharashtra 411019.\n"
            "Troikka 50 x 350 =17500 + 1500(previous pending)\n"
            "Courier charge 500\n"
            "19.500/- BALANCE\n"
            "Sending 30 pcs\nTRACKON Prepaid\nYour order is confirmed"
        )
        receipt = WhatsAppNormalizer.canonicalize(raw)
        self.assertEqual(receipt.customer_name, "Abdulla")
        self.assertEqual(receipt.phone, "9373892042")
        self.assertEqual(receipt.previous_pending, 1500)
        self.assertEqual(receipt.courier_charge, 500)
        self.assertEqual(receipt.balance_due, 19500)
        self.assertEqual(receipt.total_amount, 19500)
        self.assertEqual(receipt.carrier, "TRACKON")
        self.assertEqual(receipt.payment_mode, "Prepaid")

    def test_canonicalize_nasarudheen_unicode_multiply_and_courier(self) -> None:
        from services.vqlake.whatsapp_daemon import WhatsAppNormalizer

        raw = (
            "Nasarudheen\nAddress :-KALATHIL\nPin Code :-678583\n"
            "Contact Number :-6282416184\n"
            "Green 320×20=6400+500=6900"
        )
        receipt = WhatsAppNormalizer.canonicalize(raw)
        self.assertEqual(receipt.customer_name, "Nasarudheen")
        self.assertEqual(receipt.phone, "6282416184")
        self.assertEqual(receipt.pincode, "678583")
        self.assertEqual(receipt.courier_charge, 500)
        self.assertEqual(receipt.total_amount, 6900)
        self.assertEqual(len(receipt.items), 1)
        self.assertEqual(receipt.items[0].line_total, 6400)

    def test_canonicalize_ruchi_sanghavi_inline_courier(self) -> None:
        from services.vqlake.whatsapp_daemon import WhatsAppNormalizer

        raw = (
            "Order\nRuchi Sanghavi\n7567128120\n"
            "Paal, Surat, Gujarat 395009\n"
            "Mephro 20 x 230 =4,600 Cash on delivery\n"
            "Courier charge 200\nSHIPMOZO COD"
        )
        receipt = WhatsAppNormalizer.canonicalize(raw)
        self.assertEqual(receipt.customer_name, "Ruchi Sanghavi")
        self.assertEqual(receipt.courier_charge, 200)
        self.assertEqual(receipt.total_amount, 4800)
        self.assertEqual(receipt.payment_mode, "COD")
        self.assertEqual(receipt.carrier, "SHIPMOZO")

    def test_canonicalize_amnish_saini_received_prepaid_and_courier(self) -> None:
        from services.vqlake.whatsapp_daemon import WhatsAppNormalizer

        raw = (
            "Order\nAmnish Saini\n8283098405\n"
            "Mojowal, Naya Nangal, Punjab 140126\n"
            "Napro  25pc  6250 Received Prepaid\n"
            "COURIER 300\nShipmozo Prepaid"
        )
        receipt = WhatsAppNormalizer.canonicalize(raw)
        self.assertEqual(receipt.customer_name, "Amnish Saini")
        self.assertEqual(receipt.courier_charge, 300)
        self.assertEqual(receipt.total_amount, 6550)
        self.assertEqual(receipt.payment_mode, "Prepaid")
        self.assertEqual(receipt.carrier, "Shipmozo")

    def test_persist_canonical_order_to_ssot_writes_sqlite(self) -> None:
        from services.vqlake.ssot_store import SSOTStore
        from services.vqlake.whatsapp_daemon import persist_canonical_order_to_ssot

        with tempfile.TemporaryDirectory() as tmpdir:
            store = SSOTStore(Path(tmpdir) / "test_ssot.db")
            raw = (
                "Abdulla\n9373892042\nabdulla14110@gmail.com\n"
                "A & block:, D-1, AKURDI INDUSTRIAL ESTATE, Maharashtra 411019.\n"
                "Troikka 50 x 350 =17500 + 1500(previous pending)\n"
                "Courier charge 500\n"
                "19.500/- BALANCE\n"
                "Sending 30 pcs\nTRACKON Prepaid\nYour order is confirmed"
            )
            order_rec, canonical = persist_canonical_order_to_ssot(
                order_id="ord_canonical_01",
                raw_text=raw,
                store=store,
                sender="Operator",
                time_str="18:30",
            )
            self.assertIsNotNone(order_rec)
            self.assertEqual(canonical.total_amount, 19500)
            saved = store.get_order("ord_canonical_01")
            self.assertIsNotNone(saved)
            self.assertEqual(saved.customer_name, "Abdulla")
            self.assertEqual(saved.phone, "9373892042")



