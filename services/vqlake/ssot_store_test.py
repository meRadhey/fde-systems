import sqlite3
from datetime import datetime, timezone
#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for services/vqlake/ssot_store.py."""

from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.vqlake.models import (
    BankTransaction,
    CustomerProfile,
    OrderLineItemRecord,
    ReconciliationMatch,
    WhatsAppOrderRecord,
)
from services.vqlake.ssot_store import SSOTStore


class TestSSOTStore(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_ssot.db"
        self.store = SSOTStore(db_path=self.db_path)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_save_and_get_order(self):
        item = OrderLineItemRecord(
            name="Napro",
            quantity=25,
            rate_paisa=18000,
            amount_paisa=450000,
        )
        order = WhatsAppOrderRecord(
            order_id="ord_test_001",
            sender="Vishal Tuli",
            timestamp_str="4:53 am",
            raw_text="Order MR. JOBIN ...",
            normalized_text="Order\nMR. JOBIN\n6238351658...",
            customer_name="MR. JOBIN",
            phone="6238351658",
            address="Near Newman College Road, Kerala 686662",
            pincode="686662",
            goods_amount_paisa=450000,
            courier_amount_paisa=0,
            total_amount_paisa=450000,
            payment_mode="COD",
            advance_amount_paisa=250000,
            paid_to="PayZapp",
            courier_type="Trackon",
            line_items=[item],
        )

        # Save order
        self.assertTrue(self.store.save_order(order))

        # Retrieve order
        retrieved = self.store.get_order("ord_test_001")
        self.assertIsNotNone(retrieved)
        self.assertEqual(retrieved.order_id, "ord_test_001")
        self.assertEqual(retrieved.customer_name, "MR. JOBIN")
        self.assertEqual(retrieved.phone, "6238351658")
        self.assertEqual(retrieved.total_amount_paisa, 450000)
        self.assertEqual(retrieved.advance_amount_paisa, 250000)
        self.assertEqual(len(retrieved.line_items), 1)
        self.assertEqual(retrieved.line_items[0].name, "Napro")
        self.assertEqual(retrieved.status, "INGESTED")

    def test_update_order_status_and_keys(self):
        item = OrderLineItemRecord(name="Goods", quantity=1, rate_paisa=10000, amount_paisa=10000)
        order = WhatsAppOrderRecord(
            order_id="ord_test_002",
            customer_name="Ramesh",
            phone="9876543210",
            raw_text="Order Ramesh...",
            normalized_text="Order\nRamesh\n9876543210...",
            address="Delhi 110001",
            goods_amount_paisa=10000,
            total_amount_paisa=10000,
            payment_mode="PREPAID",
            line_items=[item],
        )
        self.store.save_order(order)

        # Update to POSTED_SLACK
        self.store.update_order_status(
            "ord_test_002",
            status="POSTED_SLACK",
            slack_ts="1795000000.123456",
            slack_channel="C0AD21EQZQB",
        )
        updated = self.store.get_order("ord_test_002")
        self.assertEqual(updated.status, "POSTED_SLACK")
        self.assertEqual(updated.slack_ts, "1795000000.123456")

        # Update to INVOICE_BUILT
        self.store.update_order_status(
            "ord_test_002",
            status="INVOICE_BUILT",
            zoho_invoice_number="VQ/26-27/1088",
        )
        updated2 = self.store.get_order("ord_test_002")
        self.assertEqual(updated2.status, "INVOICE_BUILT")
        self.assertEqual(updated2.zoho_invoice_number, "VQ/26-27/1088")

    def test_bank_transaction_and_reconciliation_record(self):
        item = OrderLineItemRecord(name="ItemA", quantity=1, rate_paisa=50000, amount_paisa=50000)
        order = WhatsAppOrderRecord(
            order_id="ord_test_003",
            customer_name="Suresh",
            phone="8888888888",
            raw_text="Order Suresh...",
            normalized_text="Order\nSuresh...",
            address="Pune 411001",
            goods_amount_paisa=50000,
            total_amount_paisa=50000,
            payment_mode="PREPAID",
            status="INVOICE_BUILT",
            line_items=[item],
        )
        self.store.save_order(order)

        bank_tx = BankTransaction(
            transaction_id="TX_HDFC_001",
            bank_account="HDFC",
            date="2026-11-24",
            amount_paisa=50000,
            transaction_type="CREDIT",
            reference_number="UPI/8888888888",
        )
        self.store.save_bank_transaction(bank_tx)

        match = ReconciliationMatch(
            order_id="ord_test_003",
            transaction_id="TX_HDFC_001",
            customer_name="Suresh",
            amount_paisa=50000,
            bank_account="HDFC",
            match_type="CONFIRMED_MATCH",
            confidence_score=1.0,
            notes="Unique exact match",
        )
        self.assertTrue(self.store.record_reconciliation(match))

        # Assert status transition in orders and bank_transactions
        o = self.store.get_order("ord_test_003")
        self.assertEqual(o.status, "RECONCILED")
        self.assertEqual(o.reconciliation_id, "TX_HDFC_001")

        txs = self.store.list_bank_transactions(status="RECONCILED")
        self.assertEqual(len(txs), 1)
        self.assertEqual(txs[0].transaction_id, "TX_HDFC_001")

    def test_customer_profile_upsert_and_lookup_by_phone(self):
        prof = CustomerProfile(
            phone="9579064702",
            customer_name="Jalindre ransingh",
            aliases=["jalindre", "rutwik"],
            address="Flat. No: 101, Plot no 26, Sadguru apartment Sarasnagar, Maharashtra 414001",
            pincode="414001",
            email="rutwikithape7@gmail.com",
            preferred_carrier="DTDC COD",
            preferred_bank="HDFC OD",
            payment_mode="COD",
        )
        self.assertTrue(self.store.upsert_customer_profile(prof))

        # Lookup by exact 10-digit phone
        found1 = self.store.get_customer_profile(phone="9579064702")
        self.assertIsNotNone(found1)
        self.assertEqual(found1.customer_name, "Jalindre ransingh")
        self.assertEqual(found1.preferred_carrier, "DTDC COD")
        self.assertEqual(found1.email, "rutwikithape7@gmail.com")

        # Lookup by phone with formatting / +91
        found2 = self.store.get_customer_profile(phone="+91-9579064702")
        self.assertIsNotNone(found2)
        self.assertEqual(found2.phone, "9579064702")

    def test_customer_profile_lookup_by_name_and_alias(self):
        prof = CustomerProfile(
            phone="9037140818",
            customer_name="ROBIN R",
            aliases=["robin", "robin r"],
            address="uchakkada sisilipuram venganoor p o, Thiruvananthapuram 695523",
            pincode="695523",
            preferred_carrier="DTDC COD",
            preferred_bank="PayZapp",
            payment_mode="COD",
        )
        self.store.upsert_customer_profile(prof)

        # Lookup by exact name
        found_name = self.store.get_customer_profile(name="ROBIN R")
        self.assertIsNotNone(found_name)
        self.assertEqual(found_name.phone, "9037140818")

        # Lookup by alias
        found_alias = self.store.get_customer_profile(name="robin")
        self.assertIsNotNone(found_alias)
        self.assertEqual(found_alias.phone, "9037140818")

    def test_seed_customer_profiles_from_history(self):
        item = OrderLineItemRecord(name="Goods", quantity=1, rate_paisa=50000, amount_paisa=50000)
        order = WhatsAppOrderRecord(
            order_id="ord_seed_001",
            customer_name="Vishesh",
            phone="8919214018",
            raw_text="Order Vishesh...",
            normalized_text="Order\nVishesh\n8919214018...",
            address="House no. 13-1-837/6, Mangalhat, Hyderabad 500006",
            pincode="500006",
            goods_amount_paisa=50000,
            total_amount_paisa=50000,
            payment_mode="PREPAID",
            paid_to="PayZapp",
            courier_type="Trackon",
            line_items=[item],
        )
        self.store.save_order(order)

        seeded_count = self.store.seed_customer_profiles_from_history()
        self.assertGreaterEqual(seeded_count, 1)

        prof = self.store.get_customer_profile(phone="8919214018")
        self.assertIsNotNone(prof)
        self.assertEqual(prof.customer_name, "Vishesh")
        self.assertEqual(prof.pincode, "500006")
        self.assertEqual(prof.preferred_bank, "PayZapp")

    def test_ssot_store_sha256_audit_logging(self):
        """Valve: Asserts order insertion writes SHA-256 hash-chained audit log."""
        self.assertIsNotNone(self.store.audit_logger)
        item = OrderLineItemRecord(name="Goods", quantity=1, rate_paisa=1000, amount_paisa=1000)
        order = WhatsAppOrderRecord(
            order_id="ord_audit_test",
            customer_name="AuditTestUser",
            phone="9999999999",
            raw_text="Audit test",
            normalized_text="Audit test",
            address="Test Address",
            pincode="110001",
            goods_amount_paisa=1000,
            total_amount_paisa=1000,
            payment_mode="PREPAID",
            paid_to="PayZapp",
            courier_type="Trackon",
            line_items=[item],
        )
        self.store.save_order(order)
        valid, count, err = self.store.audit_logger.verify_chain()
        self.assertTrue(valid)
        self.assertGreaterEqual(count, 1)
        self.assertIsNone(err)



    def test_foreign_keys_enforced_on_orphans(self) -> None:
        """Asserts PRAGMA foreign_keys = ON prevents inserting orphaned line items."""
        with self.store._get_connection() as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("""
                    INSERT INTO order_line_items (order_id, name, quantity, rate_paisa, amount_paisa)
                    VALUES ('NON_EXISTENT_ORDER', 'Widget', 1, 100, 100);
                """)

    def test_held_status_persistence(self) -> None:
        """Asserts HELD status can be saved and retrieved in SQLite SSOT."""
        order = WhatsAppOrderRecord(
            order_id="ORD-TEST-HELD-01",
            raw_text="Order HELD",
            normalized_text="Order HELD",
            customer_name="Held Customer",
            phone="9876543210",
            address="Some Address",
            pincode="700001",
            goods_amount_paisa=50000,
            total_amount_paisa=50000,
            payment_mode="PREPAID",
            status="HELD",
            line_items=[],
        )
        self.store.save_order(order)
        fetched = self.store.get_order("ORD-TEST-HELD-01")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched.status, "HELD")

    def test_monetary_bounds_enforcement_advance_and_paid(self) -> None:
        """Asserts advance > total and paid > total raise explicit ValueError."""
        with self.assertRaises(ValueError):
            WhatsAppOrderRecord(
                order_id="ORD-OVER-ADV",
                raw_text="Order Bad Adv",
                normalized_text="Order Bad Adv",
                customer_name="Bad Adv",
                phone="9876543210",
                address="Some Address",
                goods_amount_paisa=50000,
                total_amount_paisa=50000,
                payment_mode="COD",
                advance_amount_paisa=60000,
                line_items=[],
            )

        with self.assertRaises(ValueError):
            WhatsAppOrderRecord(
                order_id="ORD-OVER-PAID",
                raw_text="Order Bad Paid",
                normalized_text="Order Bad Paid",
                customer_name="Bad Paid",
                phone="9876543210",
                address="Some Address",
                goods_amount_paisa=50000,
                total_amount_paisa=50000,
                payment_mode="PREPAID",
                paid_amount_paisa=60000,
                line_items=[],
            )

    def test_slack_ts_deduplication(self) -> None:
        """Asserts two distinct orders sharing same slack_ts cannot be inserted."""
        order1 = WhatsAppOrderRecord(
            order_id="ORD-SLACK-01",
            raw_text="Order Slack 1",
            normalized_text="Order Slack 1",
            customer_name="Slack Cust 1",
            phone="9876543210",
            address="Address 1",
            goods_amount_paisa=50000,
            total_amount_paisa=50000,
            payment_mode="PREPAID",
            slack_ts="1795000001.000100",
            line_items=[],
        )
        self.store.save_order(order1)

        order2 = WhatsAppOrderRecord(
            order_id="ORD-SLACK-02",
            raw_text="Order Slack 2",
            normalized_text="Order Slack 2",
            customer_name="Slack Cust 2",
            phone="9876543211",
            address="Address 2",
            goods_amount_paisa=50000,
            total_amount_paisa=50000,
            payment_mode="PREPAID",
            slack_ts="1795000001.000100",
            line_items=[],
        )
        with self.assertRaises(ValueError):
            self.store.save_order(order2)

    def test_cod_courier_remittance_record(self) -> None:
        """Asserts COD courier remittance records with audit logging and upper bounds."""
        now_utc = datetime.now(timezone.utc)
        order = WhatsAppOrderRecord(
            order_id="ORD-COD-REMIT-01",
            raw_text="Order COD Remit",
            normalized_text="Order COD Remit",
            customer_name="COD Remit Cust",
            phone="9876543210",
            address="Address COD",
            goods_amount_paisa=500000,
            total_amount_paisa=500000,
            payment_mode="COD",
            advance_amount_paisa=200000,
            line_items=[],
        )
        self.store.save_order(order)
        ok = self.store.record_cod_remittance(
            order_id="ORD-COD-REMIT-01",
            transaction_id="TX_COURIER_01",
            amount_paisa=300000,
            now_utc=now_utc,
        )
        self.assertTrue(ok)
        with self.store._get_connection() as conn:
            row = conn.execute("SELECT cod_remitted_paisa, cod_remittance_status FROM orders WHERE order_id = 'ORD-COD-REMIT-01'").fetchone()
            self.assertEqual(row["cod_remitted_paisa"], 300000)
            self.assertEqual(row["cod_remittance_status"], "REMITTED")

        with self.assertRaises(ValueError):
            self.store.record_cod_remittance(
                order_id="ORD-COD-REMIT-01",
                transaction_id="TX_COURIER_02",
                amount_paisa=1000,
                now_utc=now_utc,
            )

if __name__ == "__main__":
    unittest.main()
