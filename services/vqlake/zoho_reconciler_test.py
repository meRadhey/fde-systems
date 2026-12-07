#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for services/vqlake/zoho_reconciler.py.

Verifies:
1. Parsing and total reconciliation of Zoho invoices.
2. Indian GST statutory tax split rules (Delhi 07: CGST+SGST vs Inter-state: IGST).
3. Flagging wrong-state tax splits (IGST on Delhi or CGST/SGST on Inter-state).
4. Line-item math validation and 0-paisa drift enforcement.
"""

from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.vqlake.models import (
    OrderLineItemRecord,
    WhatsAppOrderRecord,
)
from services.vqlake.ssot_store import SSOTStore
from services.vqlake.zoho_reconciler import ZohoReconciler


class TestZohoReconcilerGSTSplits(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_ssot.db"
        self.store = SSOTStore(db_path=self.db_path)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_intra_state_delhi_cgst_sgst_valid(self):
        """Proves valid Delhi (07) invoice with CGST+SGST passes with 0 discrepancies."""
        order = WhatsAppOrderRecord(
            order_id="ord_delhi_01",
            customer_name="Rohit Sharma",
            phone="9811122233",
            raw_text="Order Napro 10",
            normalized_text="Order\nNapro 10",
            address="Connaught Place, New Delhi",
            pincode="110001",
            goods_amount_paisa=118000,
            courier_amount_paisa=0,
            total_amount_paisa=118000,
            payment_mode="PREPAID",
        )
        invoice = {
            "invoice_number": "INV-DL-001",
            "date": "2026-11-20",
            "total": Decimal("1180.00"),
            "cgst_amount": Decimal("90.00"),  # 9%
            "sgst_amount": Decimal("90.00"),  # 9%
            "igst_amount": Decimal("0.00"),
            "line_items": [
                {
                    "name": "Naprophen 250mg",
                    "quantity": 10,
                    "rate": Decimal("100.00"),
                    "amount": Decimal("1000.00"),
                }
            ],
        }
        discrepancies = ZohoReconciler.verify_gst_tax_splits(invoice, order)
        self.assertEqual(discrepancies, [], f"Expected 0 discrepancies, got: {discrepancies}")

    def test_inter_state_punjab_igst_valid(self):
        """Proves valid Inter-state (Punjab 03) invoice with IGST passes with 0 discrepancies."""
        order = WhatsAppOrderRecord(
            order_id="ord_pb_01",
            customer_name="Harpreet Singh",
            phone="9876543210",
            raw_text="Order Napro 10",
            normalized_text="Order\nNapro 10",
            address="Model Town, Ludhiana, Punjab",
            pincode="141001",
            goods_amount_paisa=118000,
            courier_amount_paisa=0,
            total_amount_paisa=118000,
            payment_mode="PREPAID",
        )
        invoice = {
            "invoice_number": "INV-PB-001",
            "date": "2026-11-20",
            "total": Decimal("1180.00"),
            "cgst_amount": Decimal("0.00"),
            "sgst_amount": Decimal("0.00"),
            "igst_amount": Decimal("180.00"),  # 18%
            "line_items": [
                {
                    "name": "Naprophen 250mg",
                    "quantity": 10,
                    "rate": Decimal("100.00"),
                    "amount": Decimal("1000.00"),
                }
            ],
        }
        discrepancies = ZohoReconciler.verify_gst_tax_splits(invoice, order)
        self.assertEqual(discrepancies, [], f"Expected 0 discrepancies, got: {discrepancies}")

    def test_flag_wrong_state_tax_splits(self):
        """Proves IGST on Delhi intra-state or CGST/SGST on inter-state is flagged."""
        # Case A: Delhi order with IGST charged
        delhi_order = WhatsAppOrderRecord(
            order_id="ord_delhi_bad",
            customer_name="Delhi User",
            phone="9811122233",
            raw_text="Order",
            normalized_text="Order",
            address="New Delhi",
            pincode="110001",
            goods_amount_paisa=118000,
            total_amount_paisa=118000,
            payment_mode="PREPAID",
        )
        bad_delhi_inv = {
            "invoice_number": "INV-BAD-DL",
            "total": Decimal("1180.00"),
            "cgst_amount": Decimal("0.00"),
            "sgst_amount": Decimal("0.00"),
            "igst_amount": Decimal("180.00"),  # Wrong: IGST on intra-state
            "line_items": [
                {"name": "Item A", "quantity": 1, "rate": Decimal("1000.00"), "amount": Decimal("1000.00")}
            ],
        }
        res_a = ZohoReconciler.verify_gst_tax_splits(bad_delhi_inv, delhi_order)
        self.assertTrue(any("INVALID_TAX_SPLIT" in d and "IGST" in d for d in res_a))

        # Case B: Inter-state order (Maharashtra 27) with CGST+SGST charged
        mh_order = WhatsAppOrderRecord(
            order_id="ord_mh_bad",
            customer_name="Mumbai User",
            phone="9822233344",
            raw_text="Order",
            normalized_text="Order",
            address="Andheri East, Mumbai",
            pincode="400069",
            goods_amount_paisa=118000,
            total_amount_paisa=118000,
            payment_mode="PREPAID",
        )
        bad_mh_inv = {
            "invoice_number": "INV-BAD-MH",
            "total": Decimal("1180.00"),
            "cgst_amount": Decimal("90.00"),  # Wrong: CGST on inter-state
            "sgst_amount": Decimal("90.00"),  # Wrong: SGST on inter-state
            "igst_amount": Decimal("0.00"),
            "line_items": [
                {"name": "Item B", "quantity": 1, "rate": Decimal("1000.00"), "amount": Decimal("1000.00")}
            ],
        }
        res_b = ZohoReconciler.verify_gst_tax_splits(bad_mh_inv, mh_order)
        self.assertTrue(any("INVALID_TAX_SPLIT" in d and "CGST" in d for d in res_b))

    def test_line_item_math_and_drift_flagged(self):
        """Proves line-item math violations and invoice total drift are caught."""
        order = WhatsAppOrderRecord(
            order_id="ord_drift",
            customer_name="Test Customer",
            phone="9811122233",
            raw_text="Order",
            normalized_text="Order",
            address="New Delhi",
            pincode="110001",
            goods_amount_paisa=118000,
            total_amount_paisa=118000,
            payment_mode="PREPAID",
        )
        drift_inv = {
            "invoice_number": "INV-DRIFT",
            "total": Decimal("1200.00"),  # Drifted total: expected 1180
            "cgst_amount": Decimal("90.00"),
            "sgst_amount": Decimal("90.00"),
            "igst_amount": Decimal("0.00"),
            "line_items": [
                {
                    "name": "Item C",
                    "quantity": 5,
                    "rate": Decimal("200.00"),
                    "amount": Decimal("990.00"),  # Math error: 5 * 200 = 1000 != 990
                }
            ],
        }
        res = ZohoReconciler.verify_gst_tax_splits(drift_inv, order)
        self.assertTrue(any("LINE_ITEM_MATH_MISMATCH" in d for d in res))
        self.assertTrue(any("TOTAL_INVOICE_DRIFT" in d for d in res))

    def test_reconcile_totals_idempotent_on_duplicate_invoices(self):
        """Proves duplicate invoice_id entries are deduplicated cleanly."""
        inv = {
            "invoice_id": "INV-DUP-1",
            "invoice_number": "SI-DUP-1",
            "customer_name": "Acme",
            "total": Decimal("1180.00"),
            "balance": Decimal("0.00"),
            "status": "paid",
            "line_items": [
                {
                    "item_id": "ITEM-1",
                    "name": "Napro",
                    "quantity": 10,
                    "rate": Decimal("100.00"),
                    "amount": Decimal("1000.00"),
                },
                {
                    "item_id": "ITEM-GST",
                    "name": "GST 18%",
                    "quantity": 1,
                    "rate": Decimal("180.00"),
                    "amount": Decimal("180.00"),
                },
            ],
        }
        summary = ZohoReconciler([inv, dict(inv)]).reconcile_totals()
        self.assertEqual(summary["invoice_count"], 1)
        self.assertEqual(summary["total_invoiced_paisa"], 118000)

    def test_golden_zoho_invoices_forensic_assertions(self):
        """Proves golden_zoho_invoices.json satisfies all forensic & GST invariants."""
        fixture_path = Path(__file__).resolve().parent / "fixtures" / "golden_zoho_invoices.json"
        reconciler = ZohoReconciler(fixture_path)
        forensic = reconciler.verify_forensic_invariants()
        self.assertTrue(forensic["passed"], f"Forensic discrepancies: {forensic['discrepancies']}")
        self.assertEqual(forensic["invoice_count"], 2)
        self.assertEqual(forensic["total_invoiced_paisa"], 1770000)
        self.assertEqual(forensic["total_balance_paisa"], 590000)
        self.assertEqual(forensic["fully_paid_count"], 1)


if __name__ == "__main__":
    unittest.main()
