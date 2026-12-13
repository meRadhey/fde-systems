#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""TDD & Negative Eval Tests for Pydantic V2 Phase-2 Sales Models & SSOT Migration."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.vqlake.models import (
    BankTransaction,
    CustomerProfile,
    OrderLineItemRecord,
    SyncOutboxRecord,
    UPIPaymentSlip,
    WhatsAppOrderRecord,
    ZohoInvoice,
    ZohoInvoiceItem,
)
from services.vqlake.ssot_store import SSOTStore


class TestModelsV2StrictAndMath(unittest.TestCase):
    """Positive & negative Pydantic V2 validation tests."""

    def test_complimentary_zero_paisa_line_item_allowed(self) -> None:
        comp = OrderLineItemRecord(
            name="Termiva — VARENYAM HEALTHCARE",
            quantity=1,
            rate_paisa=0,
            amount_paisa=0,
        )
        self.assertEqual(comp.rate_paisa, 0)
        self.assertEqual(comp.amount_paisa, 0)

        order = WhatsAppOrderRecord(
            order_id="ord_comp_001",
            raw_text="Order Test",
            normalized_text="Order\nTest",
            customer_name="Amit Kumar",
            phone="9876543210",
            address="Sector 15, Noida",
            pincode="201301",
            goods_amount_paisa=230000,
            courier_amount_paisa=0,
            previous_pending_paisa=0,
            discount_amount_paisa=0,
            total_amount_paisa=230000,
            payment_mode="PREPAID",
            courier_partner="PORTER",
            line_items=[
                OrderLineItemRecord(
                    name="Deca 250mg — Russian Anabolic",
                    quantity=1,
                    rate_paisa=230000,
                    amount_paisa=230000,
                ),
                comp,
            ],
        )
        self.assertEqual(order.courier_partner, "PORTER")
        self.assertEqual(len(order.line_items), 2)

    def test_courier_partners_and_extended_fields(self) -> None:
        for partner in ("PORTER", "SHIPMOZO", "DTDC_AIR", "DTDC", "TRACKON", "DELHIVERY"):
            order = WhatsAppOrderRecord(
                order_id=f"ord_{partner}",
                raw_text="Order Test",
                normalized_text="Order\nTest",
                customer_name="Rohan",
                phone="9876543210",
                address="Okhla Phase 2, Delhi",
                pincode="110020",
                goods_amount_paisa=225000,
                courier_amount_paisa=35000,
                previous_pending_paisa=35000,
                discount_amount_paisa=0,
                total_amount_paisa=295000,
                payment_mode="PREPAID",
                paid_to="PayZapp",
                courier_partner=partner,
                landmark="Near Metro Gate 2",
                delivery_instructions="Call before delivery",
                sync_outbox="PENDING",
            )
            self.assertEqual(order.courier_partner, partner)
            self.assertEqual(order.previous_pending_paisa, 35000)
            self.assertEqual(order.landmark, "Near Metro Gate 2")
            self.assertEqual(order.delivery_instructions, "Call before delivery")
            self.assertEqual(order.sync_outbox, "PENDING")

    def test_negative_math_mismatch_with_pending_and_discount_rejected(self) -> None:
        """Negative (Exit 1): goods + courier + previous_pending - discount != total -> ValidationError."""
        with self.assertRaises(ValidationError) as ctx:
            WhatsAppOrderRecord(
                order_id="ord_bad_math",
                raw_text="Order Bad Math",
                normalized_text="Order Bad Math",
                customer_name="Bad Math",
                phone="9876543210",
                address="Delhi",
                pincode="110020",
                goods_amount_paisa=225000,
                courier_amount_paisa=35000,
                previous_pending_paisa=35000,
                discount_amount_paisa=10000,
                total_amount_paisa=295000,  # Should be 285000!
                payment_mode="PREPAID",
            )
        self.assertIn("math mismatch", str(ctx.exception).lower())

    def test_negative_strict_mode_rejects_float_or_bool_for_paisa(self) -> None:
        """Negative (Exit 1): ConfigDict(strict=True) rejects float/bool money inputs."""
        with self.assertRaises(ValidationError):
            OrderLineItemRecord(name="Deca", quantity=1, rate_paisa=2300.5, amount_paisa=2300.5)  # type: ignore[arg-type]

        with self.assertRaises(ValidationError):
            OrderLineItemRecord(name="Deca", quantity=True, rate_paisa=230000, amount_paisa=230000)  # type: ignore[arg-type]

    def test_zoho_invoice_decimal_coercion_boundary(self) -> None:
        item = ZohoInvoiceItem(
            item_id="ITEM-1",
            name="Test Blend",
            quantity=2,
            rate="1000.00",  # type: ignore[arg-type]
            amount=2000.00,  # type: ignore[arg-type]
        )
        self.assertEqual(item.rate, Decimal("1000.00"))
        self.assertEqual(item.amount, Decimal("2000.00"))
        inv = ZohoInvoice(
            invoice_id="Z1",
            invoice_number="VQ/26-27/001",
            customer_name="Test",
            total="2000.00",  # type: ignore[arg-type]
            balance=0,  # type: ignore[arg-type]
            status="paid",
            line_items=[item],
        )
        self.assertEqual(inv.total, Decimal("2000.00"))

    def test_sync_outbox_record_model(self) -> None:
        rec = SyncOutboxRecord(
            outbox_id="outbox_1",
            order_id="ord_1",
            target_system="ZOHO_BOOKS",
            payload_json='{"total": 2950}',
            status="PENDING",
        )
        self.assertEqual(rec.target_system, "ZOHO_BOOKS")
        with self.assertRaises(ValidationError):
            SyncOutboxRecord(
                outbox_id="outbox_2",
                order_id="ord_1",
                target_system="INVALID_SYS",
                payload_json="{}",
            )


class TestSSOTStorePhase2Migration(unittest.TestCase):
    """Tests idempotent migration of legacy vqlake_orders.db preserving existing rows."""

    def test_idempotent_migration_preserves_existing_orders_and_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "legacy_vqlake.db"
            # Seed a legacy Phase-1 schema (without HELD in CHECK, without rate_paisa >= 0, without new columns)
            conn = sqlite3.connect(str(db_path))
            conn.execute("""
                CREATE TABLE orders (
                    order_id TEXT PRIMARY KEY,
                    sender TEXT NOT NULL DEFAULT 'Operator',
                    timestamp_str TEXT NOT NULL DEFAULT '',
                    raw_text TEXT NOT NULL,
                    normalized_text TEXT NOT NULL,
                    customer_name TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    email TEXT,
                    address TEXT NOT NULL,
                    pincode TEXT,
                    goods_amount_paisa INTEGER NOT NULL CHECK(goods_amount_paisa > 0),
                    courier_amount_paisa INTEGER NOT NULL DEFAULT 0 CHECK(courier_amount_paisa >= 0),
                    total_amount_paisa INTEGER NOT NULL CHECK(total_amount_paisa > 0),
                    payment_mode TEXT NOT NULL CHECK(payment_mode IN ('PREPAID', 'COD')),
                    advance_amount_paisa INTEGER NOT NULL DEFAULT 0 CHECK(advance_amount_paisa >= 0),
                    paid_to TEXT,
                    courier_type TEXT,
                    status TEXT NOT NULL DEFAULT 'INGESTED' CHECK(status IN ('INGESTED', 'POSTED_SLACK', 'INVOICE_BUILT', 'RECONCILED', 'FAILED')),
                    slack_ts TEXT,
                    slack_channel TEXT,
                    zoho_invoice_id TEXT,
                    zoho_invoice_number TEXT,
                    reconciliation_id TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            conn.execute("""
                CREATE TABLE order_line_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    quantity INTEGER NOT NULL CHECK(quantity > 0),
                    rate_paisa INTEGER NOT NULL CHECK(rate_paisa > 0),
                    amount_paisa INTEGER NOT NULL CHECK(amount_paisa > 0),
                    FOREIGN KEY(order_id) REFERENCES orders(order_id) ON DELETE CASCADE
                );
            """)
            conn.execute("""
                CREATE TABLE customer_profiles (
                    phone TEXT PRIMARY KEY,
                    customer_name TEXT NOT NULL,
                    aliases_json TEXT NOT NULL DEFAULT '[]',
                    address TEXT NOT NULL,
                    pincode TEXT,
                    city TEXT,
                    state TEXT,
                    email TEXT,
                    preferred_carrier TEXT NOT NULL DEFAULT 'Trackon',
                    preferred_bank TEXT NOT NULL DEFAULT 'PayZapp',
                    payment_mode TEXT NOT NULL DEFAULT 'PREPAID' CHECK(payment_mode IN ('PREPAID', 'COD')),
                    order_count INTEGER NOT NULL DEFAULT 1 CHECK(order_count >= 1),
                    last_order_id TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, raw_text, normalized_text, customer_name, phone, address, pincode,
                    goods_amount_paisa, courier_amount_paisa, total_amount_paisa, payment_mode, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                ("ord_legacy_1", "raw", "norm", "Legacy Customer", "9876543210", "Delhi 110001", "110001", 100000, 0, 100000, "PREPAID", "INVOICE_BUILT"),
            )
            conn.execute(
                "INSERT INTO order_line_items (order_id, name, quantity, rate_paisa, amount_paisa) VALUES (?, ?, ?, ?, ?);",
                ("ord_legacy_1", "Termiva", 1, 100000, 100000),
            )
            conn.execute(
                "INSERT INTO customer_profiles (phone, customer_name, address, pincode) VALUES (?, ?, ?, ?);",
                ("9876543210", "Legacy Customer", "Delhi 110001", "110001"),
            )
            conn.commit()
            conn.close()

            # Initialize SSOTStore twice (must be idempotent!)
            store1 = SSOTStore(db_path=db_path)
            store2 = SSOTStore(db_path=db_path)

            legacy_ord = store2.get_order("ord_legacy_1")
            self.assertIsNotNone(legacy_ord)
            self.assertEqual(legacy_ord.customer_name, "Legacy Customer")
            self.assertEqual(len(legacy_ord.line_items), 1)
            prof = store2.get_customer_profile(phone="9876543210")
            self.assertIsNotNone(prof)
            self.assertEqual(prof.pincode, "110001")

            # Verify Phase-2 features work on migrated DB: complimentary ₹0 item, HELD status, previous_pending_paisa, sync_outbox
            new_ord = WhatsAppOrderRecord(
                order_id="ord_phase2_migrated",
                raw_text="Order Test",
                normalized_text="Order\nTest",
                customer_name="Phase2 User",
                phone="9876543211",
                address="Sector 15 Noida",
                pincode=None,
                goods_amount_paisa=225000,
                courier_amount_paisa=35000,
                previous_pending_paisa=35000,
                total_amount_paisa=295000,
                payment_mode="PREPAID",
                courier_partner="SHIPMOZO",
                landmark="Near Metro",
                delivery_instructions="Call first",
                status="HELD",
                sync_outbox="HELD",
                line_items=[
                    OrderLineItemRecord(name="Deca 250mg — Russian Anabolic", quantity=1, rate_paisa=225000, amount_paisa=225000),
                    OrderLineItemRecord(name="Termiva — VARENYAM HEALTHCARE", quantity=1, rate_paisa=0, amount_paisa=0),
                ],
            )
            self.assertTrue(store2.save_order(new_ord))
            loaded = store2.get_order("ord_phase2_migrated")
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.previous_pending_paisa, 35000)
            self.assertEqual(loaded.courier_partner, "SHIPMOZO")
            self.assertEqual(loaded.landmark, "Near Metro")
            self.assertEqual(loaded.delivery_instructions, "Call first")
            self.assertEqual(loaded.status, "HELD")
            self.assertEqual(len(loaded.line_items), 2)
            self.assertEqual(loaded.line_items[1].rate_paisa, 0)

            # Outbox persistence check
            outbox_id = store2.enqueue_sync_outbox(
                order_id="ord_phase2_migrated",
                target_system="ZOHO_BOOKS",
                payload_json='{"order_id": "ord_phase2_migrated"}',
                status="HELD",
            )
            self.assertTrue(bool(outbox_id))
            outbox_rows = store2.list_sync_outbox(order_id="ord_phase2_migrated")
            self.assertEqual(len(outbox_rows), 1)
            self.assertEqual(outbox_rows[0].status, "HELD")
            self.assertEqual(store1.get_order("ord_legacy_1").total_amount_paisa, 100000)

    def test_whatsapp_order_record_normalizes_91_and_0_prefixes(self):
        for raw in ("919999999999", "+919999999999", "+91 99999-99999", "09999999999"):
            order = WhatsAppOrderRecord(
                order_id="ord_phone_ok",
                timestamp_str="2026-12-13T10:00:00Z",
                raw_text="raw",
                normalized_text="norm",
                customer_name="Ramesh",
                phone=raw,
                address="Delhi",
                pincode="110001",
                state="Delhi",
                payment_mode="PREPAID",
                goods_amount_paisa=10000,
                total_amount_paisa=10000,
                received_amount_paisa=10000,
                cod_amount_paisa=0,
                status="INGESTED",
            )
            self.assertEqual(order.phone, "9999999999")

    def test_whatsapp_order_record_rejects_invalid_prefixed_phones(self):
        for bad in ("911234567890", "9199999", "9199999999999", "abc9999999"):
            with self.assertRaises(ValidationError):
                WhatsAppOrderRecord(
                    order_id="ord_phone_bad",
                    timestamp_str="2026-12-13T10:00:00Z",
                    raw_text="raw",
                    normalized_text="norm",
                    customer_name="Ramesh",
                    phone=bad,
                    address="Delhi",
                    pincode="110001",
                    state="Delhi",
                    payment_mode="PREPAID",
                    goods_amount_paisa=10000,
                    total_amount_paisa=10000,
                    received_amount_paisa=10000,
                    cod_amount_paisa=0,
                    status="INGESTED",
                )


if __name__ == "__main__":
    unittest.main()
