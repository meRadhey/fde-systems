#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic (--disable-socket) TDD tests for Phase 3 PO Engine & Expense Ingestor."""

from __future__ import annotations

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

from services.vqlake.expense_ingestor import ExpenseIngestor, run_po_expense_tick
from services.vqlake.models import BankTransaction
from services.vqlake.purchase_order_engine import PurchaseOrderEngine
from services.vqlake.ssot_store import SSOTStore


def _write_test_catalog(catalog_path: Path) -> None:
    catalog = {
        "items": [
            {"item_id": "ZOHO_ITEM_101", "name": "Test Blend 500 — Goldbond Labs"},
            {"item_id": "ZOHO_ITEM_102", "name": "5 Amino1MQ — Goldbond Labs"},
            {"item_id": "ZOHO_ITEM_103", "name": "Alpha AMP 3000mg — PureTech Pharma"},
            {"item_id": "ZOHO_ITEM_104", "name": "Pump Inject — Vanquish Nutrition"},
        ]
    }
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")


class TestPurchaseOrderAndExpensePhase3(unittest.TestCase):
    """Offline hermetic tests covering positive (Exit 0) and negative (Exit 1) Phase 3 gates."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.db_path = self.tmp_path / "vqlake_phase3_test.db"
        self.catalog_path = self.tmp_path / "zoho_items_catalog.json"
        _write_test_catalog(self.catalog_path)
        self.store = SSOTStore(self.db_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_repeated_po_autofills_from_sqlite(self) -> None:
        """Positive (Exit 0): Repeated PO auto-fills line items from SQLite purchase_orders."""
        engine = PurchaseOrderEngine(store=self.store, catalog_path=self.catalog_path)

        first = engine.create_purchase_order(
            vendor_id="VEND_GOLDBOND",
            vendor_name="Goldbond Labs Pvt Ltd",
            po_id="PO-2026-001",
            items=[
                {"raw_name": "goldbond testo 500", "quantity": 10, "rate_rupees": "1200.00"},
                {"raw_name": "5 amino1mq", "quantity": 5, "rate_rupees": "800.00"},
            ],
        )
        self.assertEqual(first.exit_code, 0)
        self.assertEqual(first.po_id, "PO-2026-001")

        # Repeated PO with items=None and auto_fill=True must copy previous vendor line items
        repeated = engine.create_purchase_order(
            vendor_id="VEND_GOLDBOND",
            vendor_name="Goldbond Labs Pvt Ltd",
            po_id="PO-2026-002",
            items=None,
            auto_fill=True,
        )
        self.assertEqual(repeated.exit_code, 0)
        self.assertEqual(repeated.status, "DRAFT")
        po_rec = self.store.get_purchase_order("PO-2026-002")
        self.assertIsNotNone(po_rec)
        self.assertEqual(po_rec["total_amount_paisa"], 1600000)
        self.assertEqual(len(po_rec["line_items"]), 2)
        self.assertEqual(po_rec["line_items"][0]["zoho_item_id"], "ZOHO_ITEM_101")
        self.assertEqual(po_rec["line_items"][1]["quantity"], 5)

    def test_same_vendor_different_items_resolves_skus_via_aliases(self) -> None:
        """Positive (Exit 0): Same vendor, different items resolves SKUs via zoho_item_aliases & SKUResolver."""
        self.store.upsert_zoho_item_alias(
            raw_alias="GB-AMP-SPECIAL",
            zoho_item_id="ZOHO_ITEM_103",
            canonical_name="Alpha AMP 3000mg — PureTech Pharma",
            vendor_id="VEND_GOLDBOND",
        )
        engine = PurchaseOrderEngine(store=self.store, catalog_path=self.catalog_path)

        res = engine.create_purchase_order(
            vendor_id="VEND_GOLDBOND",
            vendor_name="Goldbond Labs Pvt Ltd",
            po_id="PO-2026-003",
            items=[
                {"raw_name": "GB-AMP-SPECIAL", "quantity": 4, "rate_rupees": "950.00"},
                {"raw_name": "pump inject - vanquiish", "quantity": 2, "rate_rupees": "1100.00"},
            ],
        )
        self.assertEqual(res.exit_code, 0)
        po_rec = self.store.get_purchase_order("PO-2026-003")
        self.assertIsNotNone(po_rec)
        self.assertEqual(po_rec["total_amount_paisa"], 600000)
        item_ids = [li["zoho_item_id"] for li in po_rec["line_items"]]
        self.assertEqual(item_ids, ["ZOHO_ITEM_103", "ZOHO_ITEM_104"])

    def test_vendor_bill_ocr_creates_zoho_po_and_converts_to_order(self) -> None:
        """Positive (Exit 0): Vendor bill image OCR creates Zoho PO & converts to order."""
        bill_img = self.tmp_path / "vendor_bill_01.png"
        bill_img.write_bytes(b"FAKE_PNG_HEADER")

        ocr_lines = [
            "TAX INVOICE",
            "Vendor: PureTech Pharma",
            "Bill No: INV-PT-8891",
            "Date: 2026-12-10",
            "Alpha AMP 3000mg x 5 @ 900.00 = 4500.00",
            "Pump Inject x 2 @ 1000.00 = 2000.00",
            "Grand Total: Rs. 6500.00",
        ]
        created_pos = []
        converted_orders = []

        def fake_po_creator(payload):
            created_pos.append(payload)
            return {"purchaseorder_id": "ZPO-5001", "purchaseorder_number": "PO-Z-5001"}

        def fake_po_converter(zoho_po_id, payload):
            converted_orders.append((zoho_po_id, payload))
            return {"salesorder_id": "ZSO-9001", "bill_id": "ZBILL-7001"}

        engine = PurchaseOrderEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            ocr_engine=lambda _p: ocr_lines,
            zoho_po_creator=fake_po_creator,
            zoho_po_converter=fake_po_converter,
        )

        res = engine.ingest_vendor_bill_image(bill_img)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.status, "CONVERTED_TO_ORDER")
        self.assertEqual(res.zoho_po_id, "ZPO-5001")
        self.assertEqual(res.zoho_order_id, "ZSO-9001")
        self.assertEqual(len(created_pos), 1)
        self.assertEqual(len(converted_orders), 1)

        po_rec = self.store.get_purchase_order(res.po_id)
        self.assertIsNotNone(po_rec)
        self.assertEqual(po_rec["total_amount_paisa"], 650000)
        self.assertEqual(po_rec["status"], "CONVERTED_TO_ORDER")

    def test_slack_received_vs_pending_button_verifies_three_way_match(self) -> None:
        """Positive (Exit 0): Slack Received vs Pending buttons verify placed == sent == received."""
        slack_posts = []
        engine = PurchaseOrderEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            slack_poster=lambda ch, ts, txt, blocks=None: slack_posts.append((ch, ts, txt, blocks)) or True,
        )
        created = engine.create_purchase_order(
            vendor_id="VEND_PURETECH",
            vendor_name="PureTech Pharma",
            po_id="PO-3WAY-001",
            items=[
                {"raw_name": "alpha amp 3000", "quantity": 5, "rate_rupees": "900.00"},
            ],
        )
        self.assertEqual(created.exit_code, 0)
        po_rec = self.store.get_purchase_order("PO-3WAY-001")
        blocks = engine.build_po_slack_blocks(po_rec)
        action_block = next(b for b in blocks if b.get("type") == "actions")
        action_ids = [el["action_id"] for el in action_block["elements"]]
        self.assertIn("po_received", action_ids)
        self.assertIn("po_pending", action_ids)

        # Step 1: Pending callback keeps it PENDING_RECEIPT (Exit 0)
        pending_res = engine.handle_slack_po_callback(
            {"actions": [{"action_id": "po_pending", "value": json.dumps({"po_id": "PO-3WAY-001"})}]}
        )
        self.assertEqual(pending_res.exit_code, 0)
        self.assertEqual(pending_res.status, "PENDING_RECEIPT")

        # Step 2: Received callback with exact placed == sent == received (Exit 0)
        received_res = engine.handle_slack_po_callback(
            {"actions": [{"action_id": "po_received", "value": json.dumps({"po_id": "PO-3WAY-001"})}]},
            bill_items=[{"canonical_name": "Alpha AMP 3000mg — PureTech Pharma", "quantity": 5, "amount_paisa": 450000}],
            received_items=[{"canonical_name": "Alpha AMP 3000mg — PureTech Pharma", "quantity": 5, "amount_paisa": 450000}],
        )
        self.assertEqual(received_res.exit_code, 0)
        self.assertEqual(received_res.status, "RECEIVED_VERIFIED")
        self.assertEqual(self.store.get_purchase_order("PO-3WAY-001")["status"], "RECEIVED_VERIFIED")

    def test_payment_screenshot_ocr_updates_zoho_bill_and_reconciles_bank_debit(self) -> None:
        """Positive (Exit 0): Payment screenshot OCR updates Zoho Bills & Payment + reconciles bank debit."""
        pay_img = self.tmp_path / "vendor_payment_01.png"
        pay_img.write_bytes(b"FAKE_PNG_HEADER")

        # Seed matching DEBIT transaction in SQLite SSOT
        self.store.save_bank_transaction(
            BankTransaction(
                transaction_id="TX_DEBIT_9001",
                bank_account="HDFC",
                date="2026-12-11",
                amount_paisa=450000,
                transaction_type="DEBIT",
                reference_number="612345678901",
                description="UPI/612345678901/PURETECH PHARMA",
                status="UNMATCHED",
            )
        )

        zoho_payments = []
        engine = PurchaseOrderEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            ocr_engine=lambda _p: [
                "Paid successfully via Google Pay",
                "To vendor@testbank",
                "₹4,500.00",
                "UPI Ref No: 612345678901",
                "11 Dec 2026, 02:15 PM",
            ],
            zoho_bill_payment_creator=lambda payload: zoho_payments.append(payload) or {"payment_id": "ZPAY-301"},
        )
        engine.create_purchase_order(
            vendor_id="VEND_PURETECH",
            vendor_name="PureTech Pharma",
            po_id="PO-PAY-001",
            items=[{"raw_name": "alpha amp 3000", "quantity": 5, "rate_rupees": "900.00"}],
        )

        res = engine.process_payment_screenshot(
            pay_img,
            po_id="PO-PAY-001",
            ledger_category="RAW_MATERIAL_INVENTORY",
        )
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.status, "PAID_RECONCILED")
        self.assertEqual(res.zoho_payment_id, "ZPAY-301")
        self.assertEqual(res.matched_bank_tx_id, "TX_DEBIT_9001")
        self.assertEqual(res.ledger_category, "RAW_MATERIAL_INVENTORY")
        self.assertEqual(len(zoho_payments), 1)

        debits = self.store.list_bank_transactions(status="RECONCILED")
        self.assertEqual(len(debits), 1)
        self.assertEqual(debits[0].transaction_id, "TX_DEBIT_9001")

        expenses = self.store.list_expenses()
        self.assertEqual(len(expenses), 1)
        self.assertEqual(expenses[0]["ledger_category"], "RAW_MATERIAL_INVENTORY")
        self.assertEqual(expenses[0]["amount_paisa"], 450000)

    def test_imessage_and_email_expense_parser_extracts_and_categorizes(self) -> None:
        """Positive (Exit 0): iMessage + Email expense parser extracts & categorizes expenses."""
        self.store.save_bank_transaction(
            BankTransaction(
                transaction_id="TX_DEBIT_META_01",
                bank_account="HDFC",
                date="2026-12-11",
                amount_paisa=250000,
                transaction_type="DEBIT",
                reference_number="698765432109",
                description="META ADS SPEND",
                status="UNMATCHED",
            )
        )
        ingestor = ExpenseIngestor(store=self.store)

        imsg_res = ingestor.parse_imessage_expense(
            {
                "message_id": "IMSG-001",
                "sender": "BankAlert",
                "date": "2026-12-11",
                "text": "Rs. 1,450.00 debited for Trackon Courier dispatch batch UTR 611122223333",
            }
        )
        self.assertEqual(imsg_res.exit_code, 0)
        self.assertEqual(imsg_res.expense.ledger_category, "COURIER_LOGISTICS")
        self.assertEqual(imsg_res.expense.amount_paisa, 145000)

        email_res = ingestor.parse_email_expense(
            {
                "message_id": "EMAIL-001",
                "sender": "billing@meta-ads.example",
                "subject": "Meta Ads Receipt",
                "date": "2026-12-11",
                "body": "Payment of ₹2,500.00 charged for Meta Ads campaign. UTR: 698765432109",
            }
        )
        self.assertEqual(email_res.exit_code, 0)
        self.assertEqual(email_res.expense.ledger_category, "MARKETING_ADS")
        self.assertEqual(email_res.expense.amount_paisa, 250000)
        self.assertEqual(email_res.expense.matched_bank_tx_id, "TX_DEBIT_META_01")

        # Also verify periodic tick entry point works offline
        tick_summary = run_po_expense_tick(store=self.store, imessages=[], emails=[])
        self.assertEqual(tick_summary["exit_code"], 0)

    def test_negative_quantity_amount_mismatch_fails_closed_with_slack_hold(self) -> None:
        """Negative (Exit 1): Mismatch between placed PO, bill OCR, and received items fails closed."""
        slack_alerts = []
        engine = PurchaseOrderEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            slack_poster=lambda ch, ts, txt, blocks=None: slack_alerts.append((ch, ts, txt, blocks)) or True,
        )
        engine.create_purchase_order(
            vendor_id="VEND_PURETECH",
            vendor_name="PureTech Pharma",
            po_id="PO-MISMATCH-001",
            items=[{"raw_name": "alpha amp 3000", "quantity": 10, "rate_rupees": "900.00"}],
        )

        # Received only 8 instead of 10 + bill mismatch -> Exit 1 + DISCREPANCY_HOLD
        res = engine.handle_slack_po_callback(
            {
                "channel": {"id": "C0TESTCHAN"},
                "message": {"ts": "1733990000.0001"},
                "actions": [{"action_id": "po_received", "value": json.dumps({"po_id": "PO-MISMATCH-001"})}],
            },
            bill_items=[{"canonical_name": "Alpha AMP 3000mg — PureTech Pharma", "quantity": 10, "amount_paisa": 900000}],
            received_items=[{"canonical_name": "Alpha AMP 3000mg — PureTech Pharma", "quantity": 8, "amount_paisa": 720000}],
        )
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.status, "DISCREPANCY_HOLD")
        self.assertTrue(len(res.discrepancy_details) >= 1)
        self.assertEqual(self.store.get_purchase_order("PO-MISMATCH-001")["status"], "DISCREPANCY_HOLD")
        self.assertEqual(len(slack_alerts), 1)
        self.assertIn("DISCREPANCY", slack_alerts[0][2].upper())

    def test_negative_unmapped_zoho_item_alias_fails_closed(self) -> None:
        """Negative (Exit 1): Unmapped Zoho item alias fails closed."""
        engine = PurchaseOrderEngine(store=self.store, catalog_path=self.catalog_path)
        res = engine.create_purchase_order(
            vendor_id="VEND_UNKNOWN",
            vendor_name="Unknown Supplier",
            po_id="PO-UNMAPPED-001",
            items=[{"raw_name": "MYSTERY_UNMAPPED_CAPSULE_999", "quantity": 5, "rate_rupees": "500.00"}],
        )
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.status, "HELD_UNMAPPED_ITEM")
        self.assertIn("MYSTERY_UNMAPPED_CAPSULE_999", res.unmapped_items)
        self.assertIsNone(self.store.get_purchase_order("PO-UNMAPPED-001"))

    def test_negative_duplicate_payment_screenshot_utr_rejected(self) -> None:
        """Negative (Exit 1): Duplicate payment screenshot UTR is rejected fail-closed."""
        pay_img_1 = self.tmp_path / "pay_1.png"
        pay_img_2 = self.tmp_path / "pay_2.png"
        pay_img_1.write_bytes(b"PNG_1")
        pay_img_2.write_bytes(b"PNG_2")

        self.store.save_bank_transaction(
            BankTransaction(
                transaction_id="TX_DEBIT_DUP_01",
                bank_account="HDFC",
                date="2026-12-11",
                amount_paisa=450000,
                transaction_type="DEBIT",
                reference_number="655566667777",
                description="UPI/655566667777/PURETECH",
                status="UNMATCHED",
            )
        )

        ocr_lines = [
            "Paid successfully via PhonePe",
            "To vendor@testbank",
            "₹4,500.00",
            "UTR: 655566667777",
        ]
        engine = PurchaseOrderEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            ocr_engine=lambda _p: ocr_lines,
            zoho_bill_payment_creator=lambda _p: {"payment_id": "ZPAY-401"},
        )
        engine.create_purchase_order(
            vendor_id="VEND_PURETECH",
            vendor_name="PureTech Pharma",
            po_id="PO-DUP-001",
            items=[{"raw_name": "alpha amp 3000", "quantity": 5, "rate_rupees": "900.00"}],
        )
        engine.create_purchase_order(
            vendor_id="VEND_PURETECH",
            vendor_name="PureTech Pharma",
            po_id="PO-DUP-002",
            items=[{"raw_name": "alpha amp 3000", "quantity": 5, "rate_rupees": "900.00"}],
        )

        first = engine.process_payment_screenshot(pay_img_1, po_id="PO-DUP-001", ledger_category="RAW_MATERIAL_INVENTORY")
        self.assertEqual(first.exit_code, 0)

        # Replay of the exact same UTR on another PO must fail closed with Exit 1
        replay = engine.process_payment_screenshot(pay_img_2, po_id="PO-DUP-002", ledger_category="RAW_MATERIAL_INVENTORY")
        self.assertEqual(replay.exit_code, 1)
        self.assertEqual(replay.status, "REJECTED_DUPLICATE_UTR")
        self.assertEqual(replay.reason, "DUPLICATE_UTR")

    def test_whatsapp_daemon_periodic_tick_wires_po_expense_tick(self) -> None:
        """Verifies whatsapp_daemon.run_daemon_loop calls run_po_expense_tick on tick 10."""
        import services.vqlake.whatsapp_daemon as wd

        tick_calls = []
        sleep_calls = []

        def fake_sleep(_sec):
            sleep_calls.append(1)
            if len(sleep_calls) >= 10:
                raise KeyboardInterrupt("stop loop after tick 10")

        with patch.object(wd, "DaemonState", return_value=wd.DaemonState(state_file=self.tmp_path / "state.json")), \
             patch.object(wd, "SSOTStore", return_value=self.store), \
             patch.object(wd, "poll_and_dispatch"), \
             patch.object(wd, "run_periodic_maintenance_tick", return_value={"exit_code": 0}), \
             patch.object(wd.signal, "signal"), \
             patch.object(wd.time, "sleep", side_effect=fake_sleep), \
             patch("services.vqlake.expense_ingestor.run_po_expense_tick", side_effect=lambda store: tick_calls.append(store) or {"exit_code": 0}):
            with self.assertRaises(KeyboardInterrupt):
                wd.run_daemon_loop(poll_interval=0.01, dry_run=True)

        self.assertEqual(len(tick_calls), 1)
        self.assertIs(tick_calls[0], self.store)


if __name__ == "__main__":
    unittest.main()
