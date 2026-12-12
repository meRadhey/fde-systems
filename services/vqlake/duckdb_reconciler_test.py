#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for services/vqlake/duckdb_reconciler.py."""

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.vqlake.duckdb_reconciler import DuckDBReconciler
from services.vqlake.models import (
    BankTransaction,
    OrderLineItemRecord,
    WhatsAppOrderRecord,
)
from services.vqlake.ssot_store import SSOTStore


class TestDuckDBReconciler(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_duckdb_ssot.db"
        self.store = SSOTStore(db_path=self.db_path)
        self.reconciler = DuckDBReconciler(self.store)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_confirmed_match_cod_advance(self):
        item = OrderLineItemRecord(name="Napro", quantity=25, rate_paisa=18000, amount_paisa=450000)
        order = WhatsAppOrderRecord(
            order_id="ord_jobin_001",
            customer_name="MR. JOBIN",
            phone="6238351658",
            raw_text="Order MR. JOBIN ...",
            normalized_text="Order\nMR. JOBIN...",
            address="Kerala 686662",
            goods_amount_paisa=450000,
            courier_amount_paisa=0,
            total_amount_paisa=450000,
            payment_mode="COD",
            advance_amount_paisa=250000,
            paid_to="PayZapp",
            status="INVOICE_BUILT",
            slack_ts="1795478019.346659",
            zoho_invoice_number="VQ/26-27/1088",
            line_items=[item],
        )
        self.store.save_order(order)

        bank_tx = BankTransaction(
            transaction_id="TX_PZ_001",
            bank_account="PayZapp",
            date="2026-11-24",
            amount_paisa=250000,
            transaction_type="CREDIT",
            reference_number="UPI/6238351658",
            description="UPI credit from Jobin",
        )
        self.store.save_bank_transaction(bank_tx)

        report = self.reconciler.audit_reconciliation()
        self.assertEqual(report.total_orders_audited, 1)
        self.assertEqual(len(report.confirmed_matches), 1)
        self.assertEqual(len(report.ambiguous_matches), 0)
        self.assertEqual(report.confirmed_matches[0].order_id, "ord_jobin_001")
        self.assertEqual(report.confirmed_matches[0].transaction_id, "TX_PZ_001")
        self.assertEqual(report.total_reconciled_paisa, 250000)

        # Execute reconciliation
        with patch.object(self.reconciler, "_post_slack_thread_reply", return_value=True):
            exec_res = self.reconciler.execute_reconciliation(report, notify_slack=True)
            self.assertEqual(len(exec_res), 1)
            self.assertEqual(exec_res[0]["status"], "RECONCILED")
            self.assertEqual(exec_res[0]["amount"], Decimal("2500.00"))
            self.assertEqual(exec_res[0]["paid_total"], Decimal("2500.00"))
            self.assertEqual(exec_res[0]["pending"], Decimal("0.00"))
            self.assertIsInstance(exec_res[0]["amount"], Decimal)
            self.assertIsInstance(exec_res[0]["paid_total"], Decimal)
            self.assertIsInstance(exec_res[0]["pending"], Decimal)

        # Verify SSOT SQLite update
        updated = self.store.get_order("ord_jobin_001")
        self.assertEqual(updated.status, "RECONCILED")
        self.assertEqual(updated.reconciliation_id, "TX_PZ_001")

    def test_ambiguous_match_detection(self):
        item = OrderLineItemRecord(name="ItemX", quantity=1, rate_paisa=200000, amount_paisa=200000)
        order = WhatsAppOrderRecord(
            order_id="ord_ambiguous_001",
            customer_name="Vikram",
            phone="9999999999",
            raw_text="Order Vikram...",
            normalized_text="Order\nVikram...",
            address="Mumbai 400001",
            goods_amount_paisa=200000,
            total_amount_paisa=200000,
            payment_mode="PREPAID",
            paid_to="HDFC",
            status="POSTED_SLACK",
            line_items=[item],
        )
        self.store.save_order(order)

        # Two transactions of identical amount ₹2,000 without identifiable description
        self.store.save_bank_transaction(BankTransaction(
            transaction_id="TX_HDFC_A", bank_account="HDFC", date="2026-11-24", amount_paisa=200000, description="NEFT INWARD"
        ))
        self.store.save_bank_transaction(BankTransaction(
            transaction_id="TX_HDFC_B", bank_account="HDFC", date="2026-11-24", amount_paisa=200000, description="IMPS INWARD"
        ))

        report = self.reconciler.audit_reconciliation()
        self.assertEqual(len(report.confirmed_matches), 0)
        self.assertEqual(len(report.ambiguous_matches), 2)
        self.assertIn("ord_ambiguous_001", report.unmatched_orders)

    def test_disambiguation_via_phone_in_description(self):
        item = OrderLineItemRecord(name="ItemY", quantity=1, rate_paisa=200000, amount_paisa=200000)
        order = WhatsAppOrderRecord(
            order_id="ord_disambiguated_001",
            customer_name="Pooja",
            phone="7777777777",
            raw_text="Order Pooja...",
            normalized_text="Order\nPooja...",
            address="Jaipur 302001",
            goods_amount_paisa=200000,
            total_amount_paisa=200000,
            payment_mode="PREPAID",
            paid_to="HDFC",
            status="INVOICE_BUILT",
            line_items=[item],
        )
        self.store.save_order(order)

        # Two transactions of ₹2,000, but one carries Pooja's phone
        self.store.save_bank_transaction(BankTransaction(
            transaction_id="TX_HDFC_1", bank_account="HDFC", date="2026-11-24", amount_paisa=200000, description="NEFT INWARD FROM OTHER"
        ))
        self.store.save_bank_transaction(BankTransaction(
            transaction_id="TX_HDFC_2", bank_account="HDFC", date="2026-11-24", amount_paisa=200000, description="UPI/7777777777/POOJA"
        ))

        report = self.reconciler.audit_reconciliation()
        self.assertEqual(len(report.confirmed_matches), 1)
        self.assertEqual(report.confirmed_matches[0].transaction_id, "TX_HDFC_2")
        self.assertAlmostEqual(report.confirmed_matches[0].confidence_score, 0.99)



    def test_cod_courier_remittance_reconciliation(self) -> None:
        """Asserts DuckDBReconciler matches courier payout credit against pending COD balance."""
        now_utc = datetime.now(timezone.utc)
        order = WhatsAppOrderRecord(
            order_id="ORD-COD-TRACKON-01",
            raw_text="Order Trackon COD",
            normalized_text="Order Trackon COD",
            customer_name="Jobin Joy",
            phone="9876543210",
            address="Kochi, Kerala",
            goods_amount_paisa=450000,
            total_amount_paisa=450000,
            payment_mode="COD",
            advance_amount_paisa=250000,
            paid_amount_paisa=250000,
            status="INVOICE_BUILT",
            courier_type="Trackon",
            line_items=[],
        )
        self.store.save_order(order)

        # Expected COD remittance = 450000 - 250000 = 200000
        tx = BankTransaction(
            transaction_id="TX_TRACKON_REMIT_01",
            bank_account="PayZapp",
            date="2026-11-30",
            amount_paisa=200000,
            transaction_type="CREDIT",
            description="TRACKON COURIER COD REMITTANCE PAYOUT",
            status="UNMATCHED",
        )
        self.store.save_bank_transaction(tx)

        reconciler = DuckDBReconciler(self.store)
        results = reconciler.reconcile_cod_remittances(now_utc=now_utc)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["order_id"], "ORD-COD-TRACKON-01")
        self.assertEqual(results[0]["amount_paisa"], 200000)

        # Check DB state
        with self.store._get_connection() as conn:
            row = conn.execute("SELECT cod_remitted_paisa, cod_remittance_status FROM orders WHERE order_id = 'ORD-COD-TRACKON-01'").fetchone()
            self.assertEqual(row["cod_remitted_paisa"], 200000)
            self.assertEqual(row["cod_remittance_status"], "REMITTED")

            tx_row = conn.execute("SELECT status, matched_order_id FROM bank_transactions WHERE transaction_id = 'TX_TRACKON_REMIT_01'").fetchone()
            self.assertEqual(tx_row["status"], "RECONCILED")
            self.assertEqual(tx_row["matched_order_id"], "ORD-COD-TRACKON-01")

        # Idempotent second run must not double-remit or fail
        second_results = reconciler.reconcile_cod_remittances(now_utc=now_utc)
        self.assertEqual(second_results, [])
        self.assertTrue(self.store.record_cod_remittance("ORD-COD-TRACKON-01", "TX_TRACKON_REMIT_01", 200000, now_utc))
        with self.store._get_connection() as conn:
            row = conn.execute("SELECT cod_remitted_paisa FROM orders WHERE order_id = 'ORD-COD-TRACKON-01'").fetchone()
            self.assertEqual(row["cod_remitted_paisa"], 200000)

    def test_execute_reconciliation_idempotent_replay(self) -> None:
        """Asserts replaying execute_reconciliation does not double-count payments or spam Slack."""
        item = OrderLineItemRecord(name="Napro", quantity=10, rate_paisa=10000, amount_paisa=100000)
        order = WhatsAppOrderRecord(
            order_id="ord_idem_001",
            customer_name="Asha Verma",
            phone="9811112222",
            raw_text="Order Asha",
            normalized_text="Order Asha",
            address="Delhi 110001",
            goods_amount_paisa=100000,
            total_amount_paisa=100000,
            payment_mode="PREPAID",
            paid_to="PayZapp",
            status="INVOICE_BUILT",
            slack_ts="1795479999.000111",
            line_items=[item],
        )
        self.store.save_order(order)
        self.store.save_bank_transaction(BankTransaction(
            transaction_id="TX_IDEM_01",
            bank_account="PayZapp",
            date="2026-11-25",
            amount_paisa=100000,
            transaction_type="CREDIT",
            reference_number="UPI/9811112222",
            description="UPI Asha",
        ))

        report = self.reconciler.audit_reconciliation()
        self.assertEqual(len(report.confirmed_matches), 1)

        with patch.object(self.reconciler, "_post_slack_thread_reply", return_value=True) as mock_slack:
            res1 = self.reconciler.execute_reconciliation(report, notify_slack=True)
            res2 = self.reconciler.execute_reconciliation(report, notify_slack=True)
            self.assertEqual(len(res1), 1)
            self.assertEqual(len(res2), 1)
            self.assertEqual(mock_slack.call_count, 1)

        updated = self.store.get_order("ord_idem_001")
        self.assertEqual(updated.paid_amount_paisa, 100000)
        self.assertEqual(updated.status, "RECONCILED")

    def test_reconcile_zoho_invoices_deduplicates_idempotently(self) -> None:
        """Asserts duplicate Zoho invoice entries in a batch are deduplicated without double counting."""
        order = WhatsAppOrderRecord(
            order_id="ord_zoho_dup_01",
            customer_name="Rohit Sharma",
            phone="9811122233",
            raw_text="Order Napro 10",
            normalized_text="Order Napro 10",
            address="New Delhi",
            pincode="110001",
            goods_amount_paisa=118000,
            total_amount_paisa=118000,
            payment_mode="PREPAID",
            zoho_invoice_number="INV-DL-DUP-01",
        )
        self.store.save_order(order)

        inv = {
            "invoice_id": "ZINV-DUP-001",
            "invoice_number": "INV-DL-DUP-01",
            "customer_name": "Rohit Sharma",
            "total": Decimal("1180.00"),
            "balance": Decimal("0.00"),
            "status": "paid",
            "cgst_amount": Decimal("90.00"),
            "sgst_amount": Decimal("90.00"),
            "igst_amount": Decimal("0.00"),
            "line_items": [
                {
                    "item_id": "ITEM-1",
                    "name": "Naprophen 250mg",
                    "quantity": 10,
                    "rate": Decimal("100.00"),
                    "amount": Decimal("1000.00"),
                }
            ],
        }
        res = self.reconciler.reconcile_zoho_invoices([inv, dict(inv)])
        self.assertEqual(res["audited_invoices_count"], 1)
        self.assertEqual(res["duplicate_invoices_skipped"], 1)
        self.assertEqual(res["ssot_matched_count"], 1)
        self.assertEqual(res["totals_summary"]["total_invoiced_paisa"], 118000)
        self.assertEqual(res["discrepant_count"], 0)

    def test_slack_thread_reply_circuit_breaker_fallback(self) -> None:
        """Asserts _post_slack_thread_reply fails closed via slack_circuit_breaker fallback."""
        from services.vqlake.circuit_breaker import slack_circuit_breaker

        slack_circuit_breaker.reset()
        try:
            for _ in range(slack_circuit_breaker.failure_threshold):
                slack_circuit_breaker.record_failure(ConnectionError("slack outage"))
            self.assertEqual(slack_circuit_breaker.state, "OPEN")
            ok = self.reconciler._post_slack_thread_reply("C123", "123.456", "hello", "DUMMY_SLACK_TOKEN")
            self.assertFalse(ok)
        finally:
            slack_circuit_breaker.reset()

    def test_zapp_to_payzapp_matching_within_duckdb(self) -> None:
        item = OrderLineItemRecord(name="Deca", quantity=1, rate_paisa=230000, amount_paisa=230000)
        order = WhatsAppOrderRecord(
            order_id="ord_zapp_01",
            customer_name="Karan Mehta",
            phone="9876543210",
            raw_text="Order Karan deca-2300 Total 2300 Zapp",
            normalized_text="Order\nKaran Mehta",
            address="Delhi 110017",
            pincode="110017",
            goods_amount_paisa=230000,
            total_amount_paisa=230000,
            payment_mode="PREPAID",
            paid_to="Zapp",
            status="INVOICE_BUILT",
            line_items=[item],
        )
        self.store.save_order(order)
        self.store.save_bank_transaction(BankTransaction(
            transaction_id="TX_PAYZAPP_ZAPP_01",
            bank_account="PayZapp",
            date="2026-11-26",
            amount_paisa=230000,
            transaction_type="CREDIT",
            description="UPI INWARD",
            occurred_at="2026-11-26T10:15:00Z",
        ))
        report = self.reconciler.audit_reconciliation()
        self.assertEqual(len(report.confirmed_matches), 1)
        self.assertEqual(report.confirmed_matches[0].order_id, "ord_zapp_01")
        self.assertEqual(report.confirmed_matches[0].transaction_id, "TX_PAYZAPP_ZAPP_01")

    def test_multi_slip_upi_30m_window_sums(self) -> None:
        """Tests 2000+100=2100, 2000+1850=3850, and 2000+2000+1350=5350 within 30m window."""
        cases = [
            ("ord_ms_2100", "Customer A", "9876543211", 210000, [
                ("TX_MS_1A", 200000, "2026-11-26T10:00:00Z"),
                ("TX_MS_1B", 10000, "2026-11-26T10:25:00Z"),
            ]),
            ("ord_ms_3850", "Customer B", "9876543212", 385000, [
                ("TX_MS_2A", 200000, "2026-11-26T12:00:00Z"),
                ("TX_MS_2B", 185000, "2026-11-26T12:20:00Z"),
            ]),
            ("ord_ms_5350", "Customer C", "9876543213", 535000, [
                ("TX_MS_3A", 200000, "2026-11-26T14:00:00Z"),
                ("TX_MS_3B", 200000, "2026-11-26T14:10:00Z"),
                ("TX_MS_3C", 135000, "2026-11-26T14:28:00Z"),
            ]),
        ]
        for oid, cname, phone, tot_paisa, txs in cases:
            with self.subTest(order_id=oid):
                store = SSOTStore(db_path=Path(self.tmpdir.name) / f"{oid}.db")
                rec = DuckDBReconciler(store)
                store.save_order(WhatsAppOrderRecord(
                    order_id=oid,
                    customer_name=cname,
                    phone=phone,
                    raw_text=f"Order {cname}",
                    normalized_text=f"Order\n{cname}",
                    address="Delhi 110020",
                    pincode="110020",
                    goods_amount_paisa=tot_paisa,
                    total_amount_paisa=tot_paisa,
                    payment_mode="PREPAID",
                    paid_to="Zapp",
                    status="INVOICE_BUILT",
                    line_items=[OrderLineItemRecord(name="Goods", quantity=1, rate_paisa=tot_paisa, amount_paisa=tot_paisa)],
                ))
                for tx_id, amt, ts_iso in txs:
                    store.save_bank_transaction(BankTransaction(
                        transaction_id=tx_id,
                        bank_account="PayZapp",
                        date="2026-11-26",
                        amount_paisa=amt,
                        transaction_type="CREDIT",
                        description="UPI SPLIT CREDIT",
                        occurred_at=ts_iso,
                    ))

                report = rec.audit_reconciliation()
                self.assertEqual(len(report.confirmed_matches), len(txs))
                self.assertEqual(report.total_reconciled_paisa, tot_paisa)

                with patch.object(rec, "_post_slack_thread_reply", return_value=True):
                    exec_res = rec.execute_reconciliation(report, notify_slack=False)
                self.assertEqual(len(exec_res), len(txs))
                updated = store.get_order(oid)
                self.assertEqual(updated.status, "RECONCILED")
                self.assertEqual(updated.paid_amount_paisa, tot_paisa)

    def test_negative_multi_slip_outside_30m_window_not_grouped(self) -> None:
        """Credits > 30 minutes apart without phone/name/UTR must NOT be grouped."""
        self.store.save_order(WhatsAppOrderRecord(
            order_id="ord_ms_expired",
            customer_name="Late Customer",
            phone="9876543214",
            raw_text="Order Late",
            normalized_text="Order\nLate",
            address="Delhi 110020",
            pincode="110020",
            goods_amount_paisa=210000,
            total_amount_paisa=210000,
            payment_mode="PREPAID",
            paid_to="PayZapp",
            status="INVOICE_BUILT",
            line_items=[OrderLineItemRecord(name="Goods", quantity=1, rate_paisa=210000, amount_paisa=210000)],
        ))
        self.store.save_bank_transaction(BankTransaction(
            transaction_id="TX_LATE_A",
            bank_account="PayZapp",
            date="2026-11-26",
            amount_paisa=200000,
            transaction_type="CREDIT",
            description="UPI SPLIT",
            occurred_at="2026-11-26T10:00:00Z",
        ))
        self.store.save_bank_transaction(BankTransaction(
            transaction_id="TX_LATE_B",
            bank_account="PayZapp",
            date="2026-11-26",
            amount_paisa=10000,
            transaction_type="CREDIT",
            description="UPI SPLIT",
            occurred_at="2026-11-26T10:45:00Z",
        ))
        report = self.reconciler.audit_reconciliation()
        self.assertEqual(len(report.confirmed_matches), 0)
        self.assertIn("ord_ms_expired", report.unmatched_orders)

    def test_negative_utr_replay_rejected_in_multi_slip_ocr_group(self) -> None:
        from services.vqlake.models import UPIPaymentSlip
        from services.vqlake.vision_ocr import RealtimeBankCreditAuditor

        self.store.save_order(WhatsAppOrderRecord(
            order_id="ord_claimed_orig",
            customer_name="Orig",
            phone="9876543215",
            raw_text="Order Orig",
            normalized_text="Order\nOrig",
            address="Delhi 110020",
            pincode="110020",
            goods_amount_paisa=200000,
            total_amount_paisa=200000,
            payment_mode="PREPAID",
            line_items=[OrderLineItemRecord(name="Goods", quantity=1, rate_paisa=200000, amount_paisa=200000)],
        ))
        self.store.save_bank_transaction(BankTransaction(
            transaction_id="TX_CLAIMED_01",
            bank_account="PayZapp",
            date="2026-11-26",
            amount_paisa=200000,
            reference_number="UPI/555566667777",
            status="UNMATCHED",
        ))
        self.assertTrue(self.store.claim_bank_transaction("TX_CLAIMED_01", "ord_claimed_orig"))

        slips = [
            UPIPaymentSlip(upi_app="PayZapp", amount_paisa=200000, utr="555566667777", timestamp_str="26 Nov 2026, 10:00 AM"),
            UPIPaymentSlip(upi_app="PayZapp", amount_paisa=10000, utr="555566667788", timestamp_str="26 Nov 2026, 10:15 AM"),
        ]
        res = RealtimeBankCreditAuditor.verify_multi_slip_credit(slips, store=self.store, order_id="ord_new_replay")
        self.assertFalse(res.credit_confirmed)
        self.assertEqual(res.rejection_reason, "UTR_ALREADY_CLAIMED")

if __name__ == "__main__":
    unittest.main()
