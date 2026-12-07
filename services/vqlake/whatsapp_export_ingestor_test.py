# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for WhatsAppExportIngestor (--disable-socket)."""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
import os
from pathlib import Path
import tempfile
import unittest

from services.vqlake.models import WhatsAppOrderRecord
from services.vqlake.ssot_store import SSOTStore
from services.vqlake.whatsapp_export_ingestor import WhatsAppExportIngestor

IST = timezone(timedelta(hours=5, minutes=30))


class WhatsAppExportIngestorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.dir_path = Path(self.temp_dir.name)

        # Mock DB
        db_path = self.dir_path / "test_orders.db"
        lock_path = self.dir_path / "test_orders.lock"
        audit_path = self.dir_path / "test_audit.jsonl"
        self.store = SSOTStore(db_path=db_path)

    def test_parse_timestamp_ist(self) -> None:
        dt = WhatsAppExportIngestor.parse_timestamp_ist("14/05/26", "4:22 pm")
        self.assertIsNotNone(dt)
        self.assertEqual(dt.year, 2026)
        self.assertEqual(dt.month, 5)
        self.assertEqual(dt.day, 14)
        self.assertEqual(dt.tzinfo, timezone.utc)

    def test_multi_line_transcript_parsing(self) -> None:
        chat_content = """
14/09/25, 11:34 am - Dexter: IMG-20250914-WA0002.jpg (file attached)
[14/05/26, 16:22:10] Operator: Customer order
Amit
9910421367
Delhi 110001
Troikka 2pc x 500 = 1000
Total 1000
""".strip()
        chat_file = self.dir_path / "_chat.txt"
        chat_file.write_text(chat_content, encoding="utf-8")

        entries = WhatsAppExportIngestor.parse_chat_transcript(chat_file)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["sender"], "Dexter")
        self.assertEqual(entries[0]["attachments"], ["IMG-20250914-WA0002.jpg"])

        self.assertEqual(entries[1]["sender"], "Operator")
        self.assertIn("Troikka", entries[1]["raw_text"])
        self.assertIn("9910421367", entries[1]["raw_text"])

    def test_business_order_ingestion_and_idempotence(self) -> None:
        chat_content = """
[14/05/26, 16:22:10] Operator: Order
Amit
9910421367
New Delhi 110001
Troikka 2pc x 500 = 1000
Total 1000
Paid to: PayZapp
""".strip()
        chat_file = self.dir_path / "_chat.txt"
        chat_file.write_text(chat_content, encoding="utf-8")

        fy_start = datetime(2026, 4, 1, 0, 0, 0, tzinfo=timezone.utc)
        fy_end = datetime(2026, 11, 30, 23, 59, 59, tzinfo=timezone.utc)

        # First run: Ingestion
        res1 = WhatsAppExportIngestor.ingest_business_orders(
            business_dir=self.dir_path,
            store=self.store,
            fy_start_utc=fy_start,
            fy_end_utc=fy_end,
        )
        self.assertEqual(res1["orders_ingested"], 1)

        # Verify DB
        orders = self.store.list_orders()
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].customer_name, "Amit")
        self.assertEqual(orders[0].total_amount_paisa, 100000)

        # Second run: Idempotency (enriched / skipped, zero duplicate)
        res2 = WhatsAppExportIngestor.ingest_business_orders(
            business_dir=self.dir_path,
            store=self.store,
            fy_start_utc=fy_start,
            fy_end_utc=fy_end,
        )
        self.assertEqual(res2["orders_ingested"], 0)
        self.assertEqual(res2["orders_enriched"], 1)
        self.assertEqual(len(self.store.list_orders()), 1)

    def test_courier_media_indexing_and_pairing_idempotency(self) -> None:
        from services.vqlake.models import ParcelDispatchPhoto, WhatsAppOrderRecord, OrderLineItemRecord
        # Create a sample COD order
        item = OrderLineItemRecord(name="Troikka", quantity=1, rate_paisa=210000, amount_paisa=210000)
        order = WhatsAppOrderRecord(
            order_id="WAEXP-TEST-001",
            sender="Operator",
            timestamp_str="2026-10-15 12:00:00",
            raw_text="Order\nRohit Sharma\n9811223344\nDelhi 110001\nTroikka 2100\nTotal 2100\nMode: COD",
            normalized_text="Order\nRohit Sharma\n9811223344\nDelhi 110001\nTroikka 2100\nTotal 2100\nMode: COD",
            customer_name="Rohit Sharma",
            phone="9811223344",
            address="Delhi 110001",
            pincode="110001",
            goods_amount_paisa=210000,
            courier_amount_paisa=0,
            total_amount_paisa=210000,
            payment_mode="COD",
            advance_amount_paisa=0,
            line_items=[item],
            courier_partner="UNKNOWN",
            awb_number=None,
            shipment_status="PENDING_DISPATCH",
        )
        self.store.save_order(order)

        # Create Photo A (pre-booking label) and Photo B (post-booking sticker)
        photo_a = ParcelDispatchPhoto(
            photo_sha256="sha_label_a",
            group_name="VISHAL COURIER",
            capture_stage="PRE_BOOKING_LABEL",
            customer_name="Rohit Sharma",
            phone="9811223344",
            pincode="110001",
            courier_partner="DTDC",
            awb_number=None,
            cod_amount_paisa=210000,
            raw_ocr_text="Rohit Sharma 9811223344 Delhi 110001 COD 2100",
            ingested_at=datetime.now(timezone.utc).isoformat(),
        )
        photo_b = ParcelDispatchPhoto(
            photo_sha256="sha_sticker_b",
            group_name="VISHAL COURIER",
            capture_stage="POST_BOOKING_STICKER",
            customer_name="Rohit Sharma",
            phone="9811223344",
            pincode="110001",
            courier_partner="DTDC",
            awb_number="7D99887766",
            cod_amount_paisa=210000,
            raw_ocr_text="DTDC 7D99887766 Rohit Sharma 9811223344",
            ingested_at=datetime.now(timezone.utc).isoformat(),
        )

        from services.vqlake.vision_ocr import ParcelLabelExtractor
        paired = ParcelLabelExtractor.pair_parcel_photos([photo_a, photo_b], store=self.store)
        self.assertEqual(len(paired), 1)
        self.assertEqual(paired[0]["status"], "PAIRED")
        self.assertEqual(paired[0]["awb_number"], "7D99887766")
        self.assertEqual(paired[0]["shipment_status"], "DISPATCHED")

        # Verify order in store is updated to DISPATCHED
        updated_order = self.store.get_order("WAEXP-TEST-001")
        self.assertIsNotNone(updated_order)
        self.assertEqual(updated_order.shipment_status, "DISPATCHED")
        self.assertEqual(updated_order.courier_partner, "DTDC")
        self.assertEqual(updated_order.awb_number, "7D99887766")


if __name__ == "__main__":
    unittest.main()
