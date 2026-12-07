# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for ParcelLabelExtractor, CourierSheetIngestor, and 3-Way COD Reconciler."""

from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import unittest

from services.vqlake.duckdb_reconciler import CourierSheetIngestor, DuckDBReconciler
from services.vqlake.models import (
    BankTransaction,
    CourierSheetEntry,
    ParcelDispatchPhoto,
    WhatsAppOrderRecord,
)
from services.vqlake.ssot_store import SSOTStore
from services.vqlake.vision_ocr import ParcelLabelExtractor, mask_phone


class TestParcelLabelExtractor(unittest.TestCase):
    def test_mask_phone(self):
        self.assertEqual(mask_phone("9876543210"), "******3210")
        self.assertEqual(mask_phone("+919876543210"), "******3210")
        self.assertEqual(mask_phone("123"), "**********")
        self.assertEqual(mask_phone(None), "**********")

    def test_parse_parcel_lines_dtdc_cod(self):
        lines = [
            "DTDC EXPRESS",
            "DTDC COD 4000",
            "Consignee: Rahul Kumar",
            "Phone: 9876543210",
            "Pin: 110001",
            "7X123456789",
        ]
        res = ParcelLabelExtractor.parse_parcel_lines(lines)
        self.assertEqual(res["courier_partner"], "DTDC")
        self.assertEqual(res["awb_number"], "7X123456789")
        self.assertEqual(res["cod_amount_paisa"], 400000)
        self.assertEqual(res["phone"], "9876543210")
        self.assertEqual(res["pincode"], "110001")
        self.assertEqual(res["capture_stage"], "POST_BOOKING_STICKER")

    def test_parse_parcel_lines_trackon_handwritten_cod(self):
        lines = [
            "TRACKON COURIER",
            "TRACKON COD - 2400",
            "To: Suresh Singh",
            "Mob: 8877665544",
            "Pincode: 560001",
            "4000123456",
        ]
        res = ParcelLabelExtractor.parse_parcel_lines(lines)
        self.assertEqual(res["courier_partner"], "TRACKON")
        self.assertEqual(res["awb_number"], "4000123456")
        self.assertEqual(res["cod_amount_paisa"], 240000)
        self.assertEqual(res["phone"], "8877665544")
        self.assertEqual(res["pincode"], "560001")
        self.assertEqual(res["capture_stage"], "POST_BOOKING_STICKER")

    def test_parse_parcel_lines_pre_booking_label_only(self):
        lines = [
            "Order #1234",
            "Amit Sharma",
            "DTDC 3500 COD",
            "House 42, Green Park",
            "New Delhi 110016",
            "9988776655",
        ]
        res = ParcelLabelExtractor.parse_parcel_lines(lines)
        self.assertEqual(res["courier_partner"], "DTDC")
        self.assertIsNone(res["awb_number"])
        self.assertEqual(res["cod_amount_paisa"], 350000)
        self.assertEqual(res["phone"], "9988776655")
        self.assertEqual(res["pincode"], "110016")
        self.assertEqual(res["capture_stage"], "PRE_BOOKING_LABEL")

    def test_pair_parcel_photos_success(self):
        photo_a = ParcelDispatchPhoto(
            photo_sha256="sha_a_123",
            group_name="VISHAL COURIER",
            capture_stage="PRE_BOOKING_LABEL",
            customer_name="John Doe",
            phone="9876543210",
            pincode="110001",
            courier_partner="DTDC",
            awb_number=None,
            cod_amount_paisa=350000,
            ingested_at="2026-11-30T10:00:00Z",
        )
        photo_b = ParcelDispatchPhoto(
            photo_sha256="sha_b_456",
            group_name="VISHAL COURIER",
            capture_stage="POST_BOOKING_STICKER",
            customer_name="John Doe",
            phone="9876543210",
            pincode="110001",
            courier_partner="DTDC",
            awb_number="7D123456789",
            cod_amount_paisa=0,
            ingested_at="2026-11-30T11:00:00Z",
        )
        paired = ParcelLabelExtractor.pair_parcel_photos([photo_a, photo_b])
        self.assertEqual(len(paired), 1)
        self.assertEqual(paired[0]["status"], "PAIRED")
        self.assertEqual(paired[0]["awb_number"], "7D123456789")
        self.assertEqual(paired[0]["cod_amount_paisa"], 350000)
        self.assertEqual(paired[0]["shipment_status"], "DISPATCHED")

    def test_unpaired_parcel_photo_on_floor(self):
        photo_a = ParcelDispatchPhoto(
            photo_sha256="sha_unpaired_123",
            group_name="VISHAL COURIER",
            capture_stage="PRE_BOOKING_LABEL",
            customer_name="Jane Doe",
            phone="9123456780",
            pincode="400001",
            courier_partner="TRACKON",
            awb_number=None,
            cod_amount_paisa=200000,
            ingested_at="2026-11-30T10:00:00Z",
        )
        paired = ParcelLabelExtractor.pair_parcel_photos([photo_a])
        self.assertEqual(len(paired), 1)
        self.assertEqual(paired[0]["status"], "UNPAIRED_LABEL")
        self.assertIsNone(paired[0]["awb_number"])
        self.assertEqual(paired[0]["shipment_status"], "ON_FLOOR_UNBOOKED")


class TestCourierSheetIngestorAndReconciler(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_vqlake.db"
        self.store = SSOTStore(db_path=self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_ingest_csv_sheet(self):
        csv_file = Path(self.temp_dir.name) / "rohit_sheet.csv"
        csv_content = """Date,Serial,AWB,Customer Name,Destination,COD Amount,Status
2026-11-30,1,7X998877665,Vikas Gupta,Mumbai,3500,DISPATCHED
2026-11-30,2,400088776655,Anand Verma,Bangalore,2400,DELIVERED
2026-11-30,3,7D112233445,Manoj Kumar,Delhi,1800,RTO
"""
        csv_file.write_text(csv_content, encoding="utf-8")
        entries = CourierSheetIngestor.ingest_file(csv_file, store=self.store)
        self.assertEqual(len(entries), 3)

        e1 = self.store.get_courier_sheet_entry("7X998877665")
        self.assertIsNotNone(e1)
        self.assertEqual(e1.courier_partner, "DTDC")
        self.assertEqual(e1.cod_amount_paisa, 350000)
        self.assertEqual(e1.delivery_status, "DISPATCHED")

        e2 = self.store.get_courier_sheet_entry("400088776655")
        self.assertIsNotNone(e2)
        self.assertEqual(e2.courier_partner, "TRACKON")
        self.assertEqual(e2.delivery_status, "DELIVERED")

        e3 = self.store.get_courier_sheet_entry("7D112233445")
        self.assertIsNotNone(e3)
        self.assertEqual(e3.delivery_status, "RTO")

    def test_3_way_cod_reconciliation(self):
        # 1. Order 1: Dispatched & Remitted
        ord1 = WhatsAppOrderRecord(
            order_id="ORD-COD-01",
            raw_text="Order 1",
            normalized_text="Order 1",
            customer_name="Vikas Gupta",
            phone="9876543210",
            address="Mumbai, Maharashtra",
            goods_amount_paisa=400000,
            courier_amount_paisa=0,
            total_amount_paisa=400000,
            payment_mode="COD",
            advance_amount_paisa=50000,
            paid_amount_paisa=50000,
            courier_partner="DTDC",
            awb_number="7X998877665",
            shipment_status="DISPATCHED",
            cod_remitted_paisa=350000,
            cod_remittance_status="REMITTED",
        )
        self.store.save_order(ord1)

        # 2. Order 2: RTO shipment
        ord2 = WhatsAppOrderRecord(
            order_id="ORD-COD-02",
            raw_text="Order 2",
            normalized_text="Order 2",
            customer_name="Manoj Kumar",
            phone="9876543211",
            address="Delhi",
            goods_amount_paisa=180000,
            courier_amount_paisa=0,
            total_amount_paisa=180000,
            payment_mode="COD",
            advance_amount_paisa=0,
            paid_amount_paisa=0,
            courier_partner="DTDC",
            awb_number="7D112233445",
            shipment_status="RTO",
            cod_remitted_paisa=0,
            cod_remittance_status="RTO_RETURNED",
        )
        self.store.save_order(ord2)

        # 3. Order 3: Lost / Unbooked Leak (Photo A on floor without Photo B)
        ord3 = WhatsAppOrderRecord(
            order_id="ORD-COD-03",
            raw_text="Order 3",
            normalized_text="Order 3",
            customer_name="Unbooked Guy",
            phone="9876543212",
            address="Kolkata",
            goods_amount_paisa=250000,
            courier_amount_paisa=0,
            total_amount_paisa=250000,
            payment_mode="COD",
            advance_amount_paisa=0,
            paid_amount_paisa=0,
            courier_partner="UNKNOWN",
            awb_number=None,
            shipment_status="ON_FLOOR_UNBOOKED",
            cod_remitted_paisa=0,
            cod_remittance_status="NOT_APPLICABLE",
        )
        self.store.save_order(ord3)

        reconciler = DuckDBReconciler(self.store)
        report = reconciler.reconcile_cod_truth()

        summary_p = report["summary_paisa"]
        self.assertEqual(summary_p["total_cod_dispatched_paisa"], 780000)
        self.assertEqual(summary_p["advance_collected_paisa"], 50000)
        self.assertEqual(summary_p["courier_cod_remitted_paisa"], 350000)
        self.assertEqual(summary_p["rto_returned_paisa"], 180000)
        self.assertEqual(summary_p["cod_lost_leaks_paisa"], 250000)

        self.assertEqual(len(report["leaks"]), 1)
        self.assertEqual(report["leaks"][0]["order_id"], "ORD-COD-03")
        self.assertEqual(report["leaks"][0]["leak_type"], "ON_FLOOR_UNBOOKED")


if __name__ == "__main__":
    unittest.main()
