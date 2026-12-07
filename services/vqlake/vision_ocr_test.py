#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for services/vqlake/vision_ocr.py.

Verifies:
1. Extraction of UPI payment slips from Apple Vision OCR lines.
2. Exact 12-digit UTR bank credit verification.
3. Anti-fraud UTR replay lock (OCR-FRAUD-01): duplicate/already claimed UTR is rejected.
4. Ambiguous round-amount collision rejection (OCR-COLLISION-02): >1 unmatched credits without UTR.
5. Masking of UTRs in log outputs and audit entries (OCR-PII-TRACE-03).
"""

from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.vqlake.models import BankTransaction, CreditVerificationResult, UPIPaymentSlip, WhatsAppOrderRecord
from services.vqlake.ssot_store import SSOTStore
from services.vqlake.vision_ocr import (
    RealtimeBankCreditAuditor,
    UPIPaymentExtractor,
    VisionOCREngine,
    inspect_payment_screenshot,
    mask_utr,
)


class TestUPIPaymentExtractor(unittest.TestCase):

    def test_gpay_payment_slip_extraction(self):
        lines = [
            "State Bank of India",
            "Paid ₹ 1,750.00 to VANQUIISH NUTRITION",
            "Google Pay",
            "UPI transaction ID: 000000000001",
            "To: test@exampleupi",
            "18 Nov 2026, 12:28 PM",
            "Google Transaction ID: CICAgODV123456",
        ]
        self.assertTrue(UPIPaymentExtractor.is_payment_slip(lines))

        slip = UPIPaymentExtractor.parse_payment_slip(lines)
        self.assertIsNotNone(slip)
        self.assertEqual(slip.upi_app, "Google Pay")
        self.assertEqual(slip.amount_paisa, 175000)
        self.assertEqual(slip.utr, "000000000001")
        self.assertEqual(slip.target_upi_id, "test@exampleupi")
        self.assertIn("18 Nov 2026", slip.timestamp_str)

    def test_phonepe_payment_slip_extraction(self):
        lines = [
            "Transaction Successful",
            "PhonePe",
            "Paid to VANQUIISH",
            "₹ 6,000",
            "UTR: 000000000002",
            "Banking Name: HDFC BANK",
            "Debited from: XX1234",
        ]
        self.assertTrue(UPIPaymentExtractor.is_payment_slip(lines))

        slip = UPIPaymentExtractor.parse_payment_slip(lines)
        self.assertIsNotNone(slip)
        self.assertEqual(slip.upi_app, "PhonePe")
        self.assertEqual(slip.amount_paisa, 600000)
        self.assertEqual(slip.utr, "000000000002")

    def test_non_payment_image_non_blocking_fallback(self):
        lines = [
            "Product Catalog",
            "Mephro 100 tab box",
            "Contact us for bulk orders",
            "Vanquiish Nutrition",
        ]
        self.assertFalse(UPIPaymentExtractor.is_payment_slip(lines))
        slip = UPIPaymentExtractor.parse_payment_slip(lines)
        self.assertIsNone(slip)


class TestRealtimeBankCreditAuditor(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_ssot.db"
        self.store = SSOTStore(db_path=self.db_path)

        # Seed initial unmatched bank transactions
        tx = BankTransaction(
            transaction_id="TX_HDFC_999",
            bank_account="HDFC OD",
            date="2026-11-18",
            amount_paisa=175000,
            transaction_type="CREDIT",
            reference_number="UPI/000000000001/VANQUIISH",
            description="UPI credit from GPay",
            status="UNMATCHED",
        )
        self.store.save_bank_transaction(tx)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_confirm_credit_by_utr(self):
        slip = UPIPaymentSlip(
            upi_app="Google Pay",
            amount_paisa=175000,
            utr="000000000001",
            target_upi_id="test@exampleupi",
        )
        res = RealtimeBankCreditAuditor.verify_credit(slip, store=self.store, order_id="ord_123")
        self.assertTrue(res.credit_confirmed)
        self.assertEqual(res.matched_transaction_id, "TX_HDFC_999")
        self.assertEqual(res.bank_account, "HDFC OD")
        self.assertIn("********0001", res.notes)

    def test_unsettled_credit_status(self):
        slip = UPIPaymentSlip(
            upi_app="Google Pay",
            amount_paisa=999900,
            utr="000011112222",
        )
        res = RealtimeBankCreditAuditor.verify_credit(slip, store=self.store)
        self.assertFalse(res.credit_confirmed)
        self.assertEqual(res.rejection_reason, "PENDING_SETTLEMENT")
        self.assertIn("pending settlement", res.notes)

    def test_utr_replay_rejection(self):
        """Fix OCR-FRAUD-01: Proves duplicate/already claimed UTR replay is rejected."""
        # 1. Save valid parent orders in SSOT to satisfy FK constraint
        self.store.save_order(WhatsAppOrderRecord(
            order_id="ord_orig",
            customer_name="Original Customer",
            phone="9811122233",
            raw_text="Order Orig",
            normalized_text="Order\nOrig",
            address="Delhi",
            pincode="110001",
            goods_amount_paisa=175000,
            courier_amount_paisa=0,
            total_amount_paisa=175000,
            payment_mode="PREPAID",
        ))
        self.store.save_order(WhatsAppOrderRecord(
            order_id="ord_replay",
            customer_name="Replay Customer",
            phone="9822233344",
            raw_text="Order Replay",
            normalized_text="Order\nReplay",
            address="Delhi",
            pincode="110001",
            goods_amount_paisa=175000,
            courier_amount_paisa=0,
            total_amount_paisa=175000,
            payment_mode="PREPAID",
        ))

        # 2. Claim TX_HDFC_999 for order ord_orig
        claimed = self.store.claim_bank_transaction("TX_HDFC_999", "ord_orig")
        self.assertTrue(claimed)

        # 2. Attempt to verify same UTR for a second order ord_replay
        slip = UPIPaymentSlip(
            upi_app="Google Pay",
            amount_paisa=175000,
            utr="000000000001",
        )
        res = RealtimeBankCreditAuditor.verify_credit(slip, store=self.store, order_id="ord_replay")
        self.assertFalse(res.credit_confirmed)
        self.assertEqual(res.rejection_reason, "UTR_ALREADY_CLAIMED")
        self.assertIn("already claimed", res.notes)

        # 3. Verify audit log recorded UTR_REPLAY_BLOCKED event
        entries = self.store.audit_logger.read_entries()
        replay_events = [e for e in entries if e.get("event_type") == "UTR_REPLAY_BLOCKED"]
        self.assertGreaterEqual(len(replay_events), 1)
        self.assertEqual(replay_events[0]["payload"]["masked_utr"], "********0001")
        self.assertEqual(replay_events[0]["payload"]["existing_order_id"], "ord_orig")
        self.assertEqual(replay_events[0]["payload"]["attempted_order_id"], "ord_replay")

    def test_ambiguous_round_amount_collision_rejection(self):
        """Fix OCR-COLLISION-02: Proves >1 unmatched round-amount credits without UTR fail closed."""
        # Seed 2 transactions of identical round amount ₹1,000 without identifiable UTR
        self.store.save_bank_transaction(BankTransaction(
            transaction_id="TX_PZ_1000_A",
            bank_account="PayZapp",
            date="2026-11-20",
            amount_paisa=100000,
            transaction_type="CREDIT",
            description="UPI credit A",
            status="UNMATCHED",
        ))
        self.store.save_bank_transaction(BankTransaction(
            transaction_id="TX_PZ_1000_B",
            bank_account="PayZapp",
            date="2026-11-20",
            amount_paisa=100000,
            transaction_type="CREDIT",
            description="UPI credit B",
            status="UNMATCHED",
        ))

        # Payment slip with amount ₹1,000 but missing UTR
        slip = UPIPaymentSlip(
            upi_app="PayZapp",
            amount_paisa=100000,
            utr=None,
        )
        res = RealtimeBankCreditAuditor.verify_credit(slip, store=self.store, order_id="ord_ambiguous")
        self.assertFalse(res.credit_confirmed)
        self.assertEqual(res.rejection_reason, "AMBIGUOUS_AMOUNT_COLLISION")
        self.assertIn("Ambiguous match", res.notes)

    def test_unambiguous_exact_1_amount_match(self):
        """Proves exact-1 unmatched amount match succeeds when no collision exists."""
        self.store.save_bank_transaction(BankTransaction(
            transaction_id="TX_PZ_7777",
            bank_account="PayZapp",
            date="2026-11-20",
            amount_paisa=777700,
            transaction_type="CREDIT",
            description="UPI credit unique",
            status="UNMATCHED",
        ))
        slip = UPIPaymentSlip(
            upi_app="PayZapp",
            amount_paisa=777700,
            utr=None,
        )
        res = RealtimeBankCreditAuditor.verify_credit(slip, store=self.store, order_id="ord_unique")
        self.assertTrue(res.credit_confirmed)
        self.assertEqual(res.matched_transaction_id, "TX_PZ_7777")

    def test_mask_utr_helper(self):
        """Fix OCR-PII-TRACE-03: Verifies mask_utr correctly masks 12-digit UTRs."""
        self.assertEqual(mask_utr("000000000001"), "********0001")
        self.assertEqual(mask_utr("123456789012"), "********9012")
        self.assertEqual(mask_utr("5432"), "********5432")
        self.assertEqual(mask_utr("123"), "********")
        self.assertEqual(mask_utr(""), "********")
        self.assertEqual(mask_utr(None), "********")

    def test_inspect_payment_screenshot_non_blocking_on_missing_file(self):
        slip, conf = inspect_payment_screenshot("/path/to/nonexistent_file.png", store=self.store)
        self.assertIsNone(slip)
        self.assertIsNone(conf)


if __name__ == "__main__":
    unittest.main()
