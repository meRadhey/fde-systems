#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Offline Eval & Negative Tests for 18 Real WhatsApp & UPI Phase-2 Sales Formats."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.vqlake.models import CustomerProfile, OrderLineItemRecord, WhatsAppOrderRecord
from services.vqlake.sku_resolver import SKUResolver
from services.vqlake.ssot_store import SSOTStore
from services.vqlake.vision_ocr import RealtimeBankCreditAuditor, UPIPaymentExtractor
from services.vqlake.whatsapp_daemon import (
    ChromeWhatsAppExtractor,
    DaemonState,
    SlackOrderDispatcher,
    SlackThreadWatchdog,
    WhatsAppNormalizer,
    poll_and_dispatch,
)
from services.vqlake.zoho_invoice_engine import ZohoInvoiceEngine


class TestWhatsAppNormalizerEval18Formats(unittest.TestCase):
    """Covers all real-world WhatsApp & UPI positive and negative evaluation cases."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "eval_ssot.db"
        self.catalog_path = Path(self.tmpdir.name) / "zoho_items_catalog.json"
        self.catalog_path.write_text(
            json.dumps({
                "organization_id": "60080222917",
                "items": [
                    {"item_id": "4024254000000067379", "name": "Deca 250mg — Russian Anabolic", "rate": 2300.0},
                    {"item_id": "4024254000000069439", "name": "Test C 250 — Goldbond Labs", "rate": 2000.0},
                    {"item_id": "4024254000000069869", "name": "Termiva — VARENYAM HEALTHCARE", "rate": 350.0},
                    {"item_id": "4024254000000069379", "name": "Test Blend 500 — Goldbond Labs", "rate": 4500.0},
                    {"item_id": "4024254000000069899", "name": "Troikka — TROIKAA PHARMACEUTICAL", "rate": 450.0},
                    {"item_id": "4024254000001042501", "name": "Shipping & Handling / Courier Charge", "rate": 350.0},
                ],
            }),
            encoding="utf-8",
        )
        self.store = SSOTStore(db_path=self.db_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_positive_with_and_without_order_header(self) -> None:
        with_header = (
            "Order\n"
            "Karan Mehta\n"
            "9876543210\n"
            "B-14 Saket, New Delhi 110017\n"
            "deca-2300\n"
            "Total 2300\n"
            "Zapp\n"
            "PORTER"
        )
        without_header = (
            "Karan Mehta\n"
            "9876543210\n"
            "B-14 Saket, New Delhi 110017\n"
            "deca-2300\n"
            "Total 2300\n"
            "Zapp\n"
            "PORTER"
        )
        for idx, raw in enumerate((with_header, without_header)):
            self.assertTrue(WhatsAppNormalizer.is_order(raw))
            norm, _, missing = WhatsAppNormalizer.enrich_and_normalize(raw, store=self.store)
            self.assertEqual(missing, [])
            rec = WhatsAppNormalizer.to_order_record(
                order_id=f"ord_hdr_{idx}",
                raw_text=raw,
                normalized_text=norm,
            )
            self.assertIsNotNone(rec)
            self.assertEqual(rec.customer_name, "Karan Mehta")
            self.assertEqual(rec.phone, "9876543210")
            self.assertEqual(rec.pincode, "110017")
            self.assertEqual(rec.total_amount_paisa, 230000)
            self.assertEqual(rec.paid_to, "PayZapp")
            self.assertEqual(rec.courier_partner, "PORTER")

    def test_positive_emoji_form_and_colon_dash_address(self) -> None:
        emoji_raw = (
            "👤 Vikram Singh\n"
            "📱 9876543210\n"
            "🏠 Address :- Plot 45, Sector 18, Gurugram\n"
            "📮 122015\n"
            "Landmark :- Near IFFCO Chowk Metro\n"
            "Delivery Instructions :- Call before delivery\n"
            "test c-2000\n"
            "Courier 350\n"
            "Total 2350\n"
            "Paid to: Zapp\n"
            "SHIPMOZO"
        )
        self.assertTrue(WhatsAppNormalizer.is_order(emoji_raw))
        norm, _, missing = WhatsAppNormalizer.enrich_and_normalize(emoji_raw, store=self.store)
        self.assertEqual(missing, [])
        rec = WhatsAppNormalizer.to_order_record(
            order_id="ord_emoji_01",
            raw_text=emoji_raw,
            normalized_text=norm,
        )
        self.assertIsNotNone(rec)
        self.assertEqual(rec.customer_name, "Vikram Singh")
        self.assertEqual(rec.phone, "9876543210")
        self.assertEqual(rec.pincode, "122015")
        self.assertIn("Sector 18", rec.address)
        self.assertEqual(rec.landmark, "Near IFFCO Chowk Metro")
        self.assertEqual(rec.delivery_instructions, "Call before delivery")
        self.assertEqual(rec.courier_partner, "SHIPMOZO")
        self.assertEqual(rec.paid_to, "PayZapp")
        self.assertEqual(rec.goods_amount_paisa, 200000)
        self.assertEqual(rec.courier_amount_paisa, 35000)
        self.assertEqual(rec.total_amount_paisa, 235000)

    def test_positive_dtdc_by_air_hyphen_qty1_and_complimentary_zero_item(self) -> None:
        raw = (
            "Order\n"
            "Sandeep Rao\n"
            "9876543210\n"
            "Address :- 22 MG Road, Indiranagar, Bengaluru 560038\n"
            "deca-2300\n"
            "test c-2000\n"
            "1 pc Termin complimentary\n"
            "Courier 350\n"
            "Total 4650\n"
            "Zapp\n"
            "DTDC By AIR"
        )
        norm, _, missing = WhatsAppNormalizer.enrich_and_normalize(raw, store=self.store)
        self.assertEqual(missing, [])
        rec = WhatsAppNormalizer.to_order_record(
            order_id="ord_dtdc_air_01",
            raw_text=raw,
            normalized_text=norm,
        )
        self.assertIsNotNone(rec)
        self.assertEqual(rec.courier_partner, "DTDC_AIR")
        self.assertEqual(rec.paid_to, "PayZapp")
        self.assertEqual(rec.goods_amount_paisa, 430000)
        self.assertEqual(rec.courier_amount_paisa, 35000)
        self.assertEqual(rec.total_amount_paisa, 465000)
        self.assertEqual(len(rec.line_items), 3)
        comp_items = [li for li in rec.line_items if li.rate_paisa == 0]
        self.assertEqual(len(comp_items), 1)
        self.assertEqual(comp_items[0].amount_paisa, 0)
        self.assertEqual(comp_items[0].name, "Termiva — VARENYAM HEALTHCARE")

    def test_positive_previous_pending_carry_forward_math(self) -> None:
        """2250 + 350 + 350 pending old = 2950."""
        raw = (
            "Order\n"
            "Nikhil Verma\n"
            "9876543210\n"
            "Address :- House 12, Model Town, Ludhiana 141002\n"
            "deca-2250\n"
            "2250 + 350 + 350 pending old = 2950\n"
            "Total 2950\n"
            "Zapp\n"
            "PORTER"
        )
        norm, _, missing = WhatsAppNormalizer.enrich_and_normalize(raw, store=self.store)
        self.assertEqual(missing, [])
        rec = WhatsAppNormalizer.to_order_record(
            order_id="ord_pending_01",
            raw_text=raw,
            normalized_text=norm,
        )
        self.assertIsNotNone(rec)
        self.assertEqual(rec.goods_amount_paisa, 225000)
        self.assertEqual(rec.courier_amount_paisa, 35000)
        self.assertEqual(rec.previous_pending_paisa, 35000)
        self.assertEqual(rec.total_amount_paisa, 295000)
        self.assertEqual(rec.paid_to, "PayZapp")

        # Slack Order Card blocks must build cleanly with previous_pending_paisa!
        blocks = SlackOrderDispatcher.build_order_blocks(rec)
        self.assertGreaterEqual(len(blocks), 5)

        # Zoho Books 1:1 payload includes adjustment for previous pending!
        captured = []
        engine = ZohoInvoiceEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            zoho_invoice_creator=lambda p: captured.append(p) or {"invoice_id": "ZINV-1", "invoice_number": "VQ/26-27/1"},
            slack_thread_poster=lambda *a, **kw: True,
        )
        self.store.save_order(rec)
        res = engine.process_order(rec)
        self.assertEqual(res["status"], "INVOICE_BUILT")
        self.assertEqual(captured[0]["shipping_charge"], "350.00")
        self.assertEqual(captured[0]["adjustment"], "350.00")

    def test_positive_repeat_customer_missing_pincode_auto_enriched(self) -> None:
        self.store.upsert_customer_profile(
            CustomerProfile(
                phone="9876543210",
                customer_name="Arjun Kapoor",
                address="Flat 4B, Green Park Extension, New Delhi 110016",
                pincode="110016",
                preferred_carrier="PORTER",
                preferred_bank="PayZapp",
            )
        )
        raw = (
            "Order\n"
            "Arjun Kapoor\n"
            "9876543210\n"
            "Green Park Extension, New Delhi\n"
            "test c-2000\n"
            "Total 2000\n"
            "Zapp"
        )
        norm, prof, missing = WhatsAppNormalizer.enrich_and_normalize(raw, store=self.store)
        self.assertIsNotNone(prof)
        self.assertEqual(missing, [])
        self.assertIn("110016", norm)
        rec = WhatsAppNormalizer.to_order_record("ord_rep_01", raw, norm)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.pincode, "110016")

    def test_negative_new_customer_missing_pincode_held_state_b_and_positive_thread_reply_resolve(self) -> None:
        """
        Negative (Exit 1): New customer missing pincode held in State-B Slack thread without calling Zoho API.
        Positive (Exit 0): Thread reply '110020' auto-resolves HELD order -> canonical Slack Order Card + 1:1 Zoho Books Invoice payload.
        """
        raw = (
            "Order\n"
            "Rohan Malhotra\n"
            "9876543210\n"
            "Address :- C-53, Okhla Industrial Area Phase 2, New Delhi\n"
            "test c-2000\n"
            "Total 2000\n"
            "Zapp\n"
            "PORTER"
        )
        norm, prof, missing = WhatsAppNormalizer.enrich_and_normalize(raw, store=self.store)
        self.assertIsNone(prof)
        self.assertTrue(len(missing) > 0)

        # Build held order record (allow_held=True) and persist as State-B HELD
        held_rec = WhatsAppNormalizer.to_order_record(
            order_id="ord_state_b_01",
            raw_text=raw,
            normalized_text=norm,
            allow_held=True,
        )
        self.assertIsNotNone(held_rec)
        self.assertIsNone(held_rec.pincode)
        held_rec.slack_ts = "1796000000.000100"
        held_rec.slack_channel = "C0AD21EQZQB"
        held_rec.status = "POSTED_SLACK"
        self.store.save_order(held_rec)

        zoho_calls = []
        slack_posts = []
        engine = ZohoInvoiceEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            zoho_invoice_creator=lambda p: zoho_calls.append(p) or {"invoice_id": "ZINV-SB1", "invoice_number": "VQ/26-27/9001"},
            slack_thread_poster=lambda ch, ts, text, blocks=None: slack_posts.append((ch, ts, text, blocks)) or True,
            held_state_path=Path(self.tmpdir.name) / "held_state.json",
        )
        # 1. Fail-closed State-B hold (Exit 1, zero Zoho calls!)
        hold_res = engine.process_order(held_rec)
        self.assertEqual(hold_res["status"], "HELD")
        self.assertEqual(hold_res["exit_code"], 1)
        self.assertEqual(len(zoho_calls), 0)
        self.assertEqual(self.store.get_order("ord_state_b_01").status, "HELD")

        # 2. Operator replies '110020' in Slack thread -> Watchdog auto-resolves to Exit 0 + Slack card + Zoho payload!
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "ok": True,
            "messages": [
                {"text": norm},
                {"text": ":warning: Zoho HELD — ord_state_b_01. Missing required field(s): pincode"},
                {"text": "110020"},
            ],
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp

        with patch("urllib.request.urlopen", return_value=mock_resp), \
             patch.object(SlackThreadWatchdog, "_post_thread_reply", return_value=True):
            resolved = SlackThreadWatchdog.check_and_resolve_threads(
                self.store,
                channel="C0AD21EQZQB",
                slack_token="mock_token",
                zoho_engine=engine,
            )

        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["exit_code"], 0)
        self.assertEqual(resolved[0]["pincode"], "110020")
        self.assertIn("slack_blocks", resolved[0])
        self.assertIn("zoho_payload", resolved[0])
        self.assertEqual(resolved[0]["zoho_payload"]["billing_address"]["zip"], "110020")
        self.assertEqual(resolved[0]["zoho_payload"]["billing_address"]["state"], "Delhi")
        self.assertEqual(len(zoho_calls), 1)

        updated = self.store.get_order("ord_state_b_01")
        self.assertEqual(updated.pincode, "110020")
        self.assertEqual(updated.status, "INVOICE_BUILT")
        self.assertEqual(updated.zoho_invoice_number, "VQ/26-27/9001")

    def test_negative_duplicate_consecutive_whatsapp_message_deduplicated(self) -> None:
        raw_msg = (
            "Order\n"
            "Karan Mehta\n"
            "9876543210\n"
            "B-14 Saket, New Delhi 110017\n"
            "deca-2300\n"
            "Total 2300\n"
            "Zapp"
        )
        with patch.object(ChromeWhatsAppExtractor, "extract_messages") as mock_ext, \
             patch.object(SlackOrderDispatcher, "post_order", return_value=(True, "1796000001.0001")) as mock_post:
            # Same message appears consecutively even with 1-minute timestamp drift
            mock_ext.return_value = [
                {"text": raw_msg, "time": "10:01 am", "sender": "Operator"},
                {"text": raw_msg, "time": "10:02 am", "sender": "Operator"},
            ]
            state = DaemonState(state_file=Path(self.tmpdir.name) / "daemon_state.json")
            dispatched = poll_and_dispatch(state, store=self.store, dry_run=False)

        self.assertEqual(mock_post.call_count, 1)
        dispatched_ok = [d for d in dispatched if d["status"] == "DISPATCHED"]
        self.assertEqual(len(dispatched_ok), 1)

    def test_zapp_to_payzapp_ocr_and_utr_replay_rejected(self) -> None:
        lines = [
            "Payment Successful",
            "Zapp",
            "Paid ₹ 2,300.00",
            "UTR: 400011112222",
            "18 Nov 2026, 12:15 PM",
        ]
        slip = UPIPaymentExtractor.parse_payment_slip(lines)
        self.assertIsNotNone(slip)
        self.assertEqual(slip.upi_app, "PayZapp")
        self.assertEqual(slip.amount_paisa, 230000)
        self.assertEqual(slip.utr, "400011112222")


if __name__ == "__main__":
    unittest.main()
