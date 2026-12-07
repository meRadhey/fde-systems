#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit & negative tests for Autonomous Zoho Invoice Engine, Alias/HELD, and Partial Recon."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from models import BankTransaction, CustomerProfile, OrderLineItemRecord, WhatsAppOrderRecord  # noqa: E402
from sku_resolver import SKUResolver  # noqa: E402
from ssot_store import SSOTStore  # noqa: E402
from duckdb_reconciler import DuckDBReconciler  # noqa: E402
from zoho_invoice_engine import (  # noqa: E402
    ZohoInvoiceEngine,
    build_canonical_zoho_address,
    build_canonical_zoho_contact_payload,
    format_attention_with_phone,
    strip_pincode_from_address,
)


class ZohoInvoiceEngineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_vqlake.db"
        self.catalog_path = Path(self.tmpdir.name) / "zoho_items_catalog.json"
        self.catalog_path.write_text(json.dumps({
            "organization_id": "60080222917",
            "items": [
                {"item_id": "4024254000000069379", "name": "Test Blend 500 — Goldbond Labs", "rate": 4500.0},
                {"item_id": "4024254000000069869", "name": "Termiva — VARENYAM HEALTHCARE", "rate": 350.0},
                {"item_id": "4024254000001042501", "name": "Shipping & Handling / Courier Charge", "rate": 350.0},
            ],
        }))
        self.store = SSOTStore(db_path=self.db_path)
        self.held_state_path = Path(self.tmpdir.name) / "zoho_held_notified.json"

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_alias_mapping_goldbond_testo_to_test_blend_500(self) -> None:
        item_id, canonical = SKUResolver.resolve_zoho_item(
            "Goldbond Testo 500mg", catalog_path=self.catalog_path
        )
        self.assertEqual(canonical, "Test Blend 500 — Goldbond Labs")
        self.assertEqual(item_id, "4024254000000069379")

    def test_negative_unmapped_item_triggers_4_button_slack_held_alert(self) -> None:
        order = WhatsAppOrderRecord(
            order_id="ORD-HELD-001",
            raw_text="Order\nTest User\n9876543210\nUnknown Peptide 99mg 1x2000=2000\nTotal 2000 Axis\nTrackon Prepaid",
            normalized_text="Order Test User",
            customer_name="Test User",
            phone="9876543210",
            address="Delhi 110001",
            pincode="110001",
            goods_amount_paisa=200000,
            courier_amount_paisa=0,
            total_amount_paisa=200000,
            payment_mode="PREPAID",
            paid_to="Axis",
            courier_type="Trackon Prepaid",
            status="POSTED_SLACK",
            slack_ts="1795000000.123456",
            slack_channel="C0AD21EQZQB",
            line_items=[OrderLineItemRecord(name="Unknown Peptide 99mg", quantity=1, rate_paisa=200000, amount_paisa=200000)],
        )
        self.store.save_order(order)

        slack_posts = []
        zoho_calls = []

        engine = ZohoInvoiceEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            zoho_invoice_creator=lambda payload: zoho_calls.append(payload) or {},
            slack_thread_poster=lambda ch, ts, text, blocks=None: slack_posts.append((ch, ts, text, blocks)) or True,
            held_state_path=self.held_state_path,
        )
        res = engine.process_order(order)

        self.assertEqual(res["status"], "HELD")
        self.assertEqual(len(zoho_calls), 0, "Unmapped item must NOT create Zoho invoice")
        self.assertEqual(len(slack_posts), 1)
        ch, ts, text, blocks = slack_posts[0]
        self.assertEqual(ts, "1795000000.123456")
        self.assertIn("Unknown Peptide 99mg", text)
        # Verify all 4 required buttons exist in Block Kit payload
        action_texts = [
            el["text"]["text"]
            for b in (blocks or [])
            if b.get("type") == "actions"
            for el in b.get("elements", [])
        ]
        joined = " | ".join(action_texts).lower()
        self.assertIn("add new item", joined)
        self.assertIn("manual add", joined)
        self.assertIn("pop-up", joined)
        self.assertIn("discard invoice", joined)

    def test_draft_invoice_created_and_posted_to_slack_thread(self) -> None:
        order = WhatsAppOrderRecord(
            order_id="ORD-AFFAN-2100",
            raw_text="Order\nAffan\n8686717834\nTermiva 5x350=1750\nCourier charge 350\nTotal 2100 Axis\nTrackon Prepaid",
            normalized_text="Order Affan",
            customer_name="Affan",
            phone="8686717834",
            address="House no 1-11-36/1/1, Begumpet, Hyderabad 500016",
            pincode="500016",
            goods_amount_paisa=175000,
            courier_amount_paisa=35000,
            total_amount_paisa=210000,
            payment_mode="PREPAID",
            paid_to="Axis",
            courier_type="Trackon Prepaid",
            status="POSTED_SLACK",
            slack_ts="1795600000.000111",
            slack_channel="C0AD21EQZQB",
            line_items=[OrderLineItemRecord(name="Termiva", quantity=5, rate_paisa=35000, amount_paisa=175000)],
        )
        self.store.save_order(order)

        slack_posts = []
        captured_payloads = []
        def mock_zoho_create(payload):
            captured_payloads.append(payload)
            return {
                "invoice_id": "4024254000009999001",
                "invoice_number": "VQ/26-27/0999",
                "status": "draft",
            }

        engine = ZohoInvoiceEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            zoho_invoice_creator=mock_zoho_create,
            slack_thread_poster=lambda ch, ts, text, blocks=None: slack_posts.append((ch, ts, text, blocks)) or True,
        )
        res = engine.process_order(order)

        self.assertEqual(res["status"], "INVOICE_BUILT")
        self.assertEqual(res["invoice_number"], "VQ/26-27/0999")
        self.assertEqual(captured_payloads[0]["line_items"][0]["rate"], "350.00")
        self.assertEqual(captured_payloads[0]["shipping_charge"], "350.00")
        self.assertTrue(json.dumps(captured_payloads[0]))
        self.assertTrue(captured_payloads[0]["is_inclusive_tax"], "GST must be inclusive inside total amount")
        self.assertEqual(captured_payloads[0]["billing_address"]["zip"], "500016")
        self.assertEqual(
            captured_payloads[0]["billing_address"]["address"],
            "House no 1-11-36/1/1, Begumpet, Hyderabad",
        )
        self.assertEqual(captured_payloads[0]["billing_address"]["attention"], "Ph: 8686717834")
        self.assertEqual(captured_payloads[0]["line_items"][0]["description"], "")
        self.assertEqual(captured_payloads[0]["shipping_address"]["zip"], "500016")
        self.assertEqual(captured_payloads[0]["contact_payload"]["contact_name"], "Affan")
        self.assertEqual(captured_payloads[0]["contact_payload"]["billing_address"]["zip"], "500016")
        self.assertEqual(
            captured_payloads[0]["contact_payload"]["contact_persons"][0]["mobile"],
            "8686717834",
        )
        updated = self.store.get_order("ORD-AFFAN-2100")
        self.assertEqual(updated.status, "INVOICE_BUILT")
        self.assertEqual(updated.zoho_invoice_number, "VQ/26-27/0999")
        self.assertEqual(len(slack_posts), 1)
        self.assertIn("VQ/26-27/0999", slack_posts[0][2])
        self.assertEqual(slack_posts[0][1], "1795600000.000111")

    def test_partial_payment_1800_then_300_reconciles_with_green_tick(self) -> None:
        order = WhatsAppOrderRecord(
            order_id="ORD-AFFAN-2100",
            raw_text="Order Affan",
            normalized_text="Order Affan",
            customer_name="Affan",
            phone="8686717834",
            address="Hyderabad 500016",
            pincode="500016",
            goods_amount_paisa=175000,
            courier_amount_paisa=35000,
            total_amount_paisa=210000,
            payment_mode="PREPAID",
            paid_to="Axis",
            courier_type="Trackon Prepaid",
            status="INVOICE_BUILT",
            slack_ts="1795600000.000111",
            slack_channel="C0AD21EQZQB",
            zoho_invoice_id="4024254000009999001",
            zoho_invoice_number="VQ/26-27/0999",
            line_items=[OrderLineItemRecord(name="Termiva", quantity=5, rate_paisa=35000, amount_paisa=175000)],
        )
        self.store.save_order(order)

        # Tx 1: Partial ₹1,800 UPI
        tx1 = BankTransaction(
            transaction_id="TXN-00000001",
            bank_account="Axis",
            date="2026-11-25",
            amount_paisa=180000,
            transaction_type="CREDIT",
            reference_number="TXN-00000001",
            description="UPI/Affan Hyd IM/TXN-00000001",
            status="UNMATCHED",
        )
        self.store.save_bank_transaction(tx1)

        reconciler = DuckDBReconciler(self.store)
        slack_msgs = []
        reconciler._post_slack_thread_reply = lambda ch, ts, text, tok: slack_msgs.append((ts, text)) or True

        rep1 = reconciler.audit_reconciliation()
        self.assertEqual(len(rep1.confirmed_matches), 1)
        reconciler.execute_reconciliation(rep1, notify_slack=True, slack_token="DUMMY_SLACK_TOKEN")

        ord_after_1 = self.store.get_order("ORD-AFFAN-2100")
        self.assertEqual(ord_after_1.paid_amount_paisa, 180000)
        self.assertEqual(ord_after_1.status, "INVOICE_BUILT")
        self.assertIn("Partial", slack_msgs[0][1])
        self.assertIn("300", slack_msgs[0][1])

        # Tx 2: Remaining ₹300 UPI
        tx2 = BankTransaction(
            transaction_id="TXN-00000002",
            bank_account="Axis",
            date="2026-11-25",
            amount_paisa=30000,
            transaction_type="CREDIT",
            reference_number="TXN-00000002",
            description="UPI/Affan Hyd IM/TXN-00000002",
            status="UNMATCHED",
        )
        self.store.save_bank_transaction(tx2)
        rep2 = reconciler.audit_reconciliation()
        reconciler.execute_reconciliation(rep2, notify_slack=True, slack_token="DUMMY_SLACK_TOKEN")

        ord_after_2 = self.store.get_order("ORD-AFFAN-2100")
        self.assertEqual(ord_after_2.paid_amount_paisa, 210000)
        self.assertEqual(ord_after_2.status, "RECONCILED")
        self.assertIn(":white_check_mark:", slack_msgs[1][1])

    def test_negative_missing_pincode_triggers_held_alert_fail_closed(self) -> None:
        order = WhatsAppOrderRecord(
            order_id="ORD-NO-PIN-001",
            raw_text="Order NoPin",
            normalized_text="Order NoPin",
            customer_name="NoPin User",
            phone="9876543210",
            address="Some random unknown lane",
            pincode=None,
            goods_amount_paisa=35000,
            courier_amount_paisa=0,
            total_amount_paisa=35000,
            payment_mode="PREPAID",
            paid_to="Axis",
            status="POSTED_SLACK",
            slack_ts="1795600000.000222",
            slack_channel="C0AD21EQZQB",
            line_items=[OrderLineItemRecord(name="Termiva", quantity=1, rate_paisa=35000, amount_paisa=35000)],
        )
        self.store.save_order(order)
        zoho_calls = []
        slack_posts = []
        engine = ZohoInvoiceEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            zoho_invoice_creator=lambda p: zoho_calls.append(p) or {},
            slack_thread_poster=lambda ch, ts, text, blocks=None: slack_posts.append((ch, ts, text)) or True,
            held_state_path=self.held_state_path,
        )
        res = engine.process_order(order)
        self.assertEqual(res["status"], "HELD")
        self.assertEqual(len(zoho_calls), 0, "Missing pincode must fail-closed before Zoho invoice creation")
        self.assertIn("pincode", slack_posts[0][2].lower())

    def test_negative_held_slack_thread_deduplicated_across_calls_and_restarts(self) -> None:
        held_state_path = Path(self.tmpdir.name) / "dedup_held_state.json"

        pin_order = WhatsAppOrderRecord(
            order_id="ORD-HELD-DEDUP-PIN",
            raw_text="Order Dedup Pin",
            normalized_text="Order Dedup Pin",
            customer_name="Dedup Pin User",
            phone="9876543210",
            address="Some random unknown lane",
            pincode=None,
            goods_amount_paisa=35000,
            courier_amount_paisa=0,
            total_amount_paisa=35000,
            payment_mode="PREPAID",
            paid_to="Axis",
            status="POSTED_SLACK",
            slack_ts="1795600000.000333",
            slack_channel="C0AD21EQZQB",
            line_items=[OrderLineItemRecord(name="Termiva", quantity=1, rate_paisa=35000, amount_paisa=35000)],
        )
        sku_order = WhatsAppOrderRecord(
            order_id="ORD-HELD-DEDUP-SKU",
            raw_text="Order Dedup SKU",
            normalized_text="Order Dedup SKU",
            customer_name="Dedup SKU User",
            phone="9876543211",
            address="Delhi 110001",
            pincode="110001",
            goods_amount_paisa=200000,
            courier_amount_paisa=0,
            total_amount_paisa=200000,
            payment_mode="PREPAID",
            paid_to="Axis",
            status="POSTED_SLACK",
            slack_ts="1795600000.000444",
            slack_channel="C0AD21EQZQB",
            line_items=[OrderLineItemRecord(name="Unknown Peptide 99mg", quantity=1, rate_paisa=200000, amount_paisa=200000)],
        )
        self.store.save_order(pin_order)
        self.store.save_order(sku_order)

        slack_posts = []
        poster = lambda ch, ts, text, blocks=None: slack_posts.append((ch, ts, text, blocks)) or True

        engine1 = ZohoInvoiceEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            zoho_invoice_creator=lambda p: {},
            slack_thread_poster=poster,
            held_state_path=held_state_path,
        )
        res_pin_1 = engine1.process_order(pin_order)
        res_pin_2 = engine1.process_order(pin_order)
        res_sku_1 = engine1.process_order(sku_order)
        res_sku_2 = engine1.process_order(sku_order)

        self.assertEqual(res_pin_1["status"], "HELD")
        self.assertEqual(res_pin_2["status"], "HELD")
        self.assertEqual(res_sku_1["status"], "HELD")
        self.assertEqual(res_sku_2["status"], "HELD")
        self.assertEqual(len(slack_posts), 2, "Should post once per (order_id, reason_key)")
        self.assertEqual(self.store.get_order("ORD-HELD-DEDUP-PIN").status, "HELD")
        self.assertEqual(self.store.get_order("ORD-HELD-DEDUP-SKU").status, "HELD")

        # Simulate daemon restart with a new ZohoInvoiceEngine instance
        engine2 = ZohoInvoiceEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            zoho_invoice_creator=lambda p: {},
            slack_thread_poster=poster,
            held_state_path=held_state_path,
        )
        backlog_results = engine2.process_backlog()
        self.assertEqual(len(backlog_results), 2)
        self.assertEqual(len(slack_posts), 2, "Must NOT re-post HELD replies after daemon restart")

    def test_fy2627_auditor_detects_missing_and_backfills_from_ssot(self) -> None:
        from zoho_invoice_auditor import ZohoInvoiceAuditor
        order = WhatsAppOrderRecord(
            order_id="bc4d66bf6447add5",
            raw_text="Order Rohit Okhla",
            normalized_text="Order Rohit Okhla",
            customer_name="Rohit Okhla",
            phone="8700211443",
            address="C-53, DHL, Okhla Phase II, Delhi",
            pincode="110020",
            goods_amount_paisa=360000,
            courier_amount_paisa=0,
            total_amount_paisa=360000,
            payment_mode="PREPAID",
            status="INVOICE_BUILT",
            line_items=[OrderLineItemRecord(name="Termiva", quantity=1, rate_paisa=360000, amount_paisa=360000)],
        )
        self.store.save_order(order)
        invs = [{
            "invoice_id": "4024254000001525013",
            "invoice_number": "VQ/26-27/1093",
            "customer_id": "4024254000001046123",
            "customer_name": "Rohit Okhla",
            "reference_number": "bc4d66bf6447add5",
            "date": "2026-11-25",
            "status": "draft",
            "phone": "",
            "billing_address": {"address": "", "zipcode": ""},
        }]
        rep = ZohoInvoiceAuditor(store=self.store).audit_invoices(invs, "2026-04-01", "2026-11-25")
        self.assertEqual(rep["total_audited"], 1)
        self.assertEqual(rep["missing_address_count"], 1)
        self.assertEqual(rep["backfill_candidates_count"], 1)
        self.assertEqual(rep["backfill_candidates"][0]["zip"], "110020")
        self.assertNotIn("zipcode", rep["backfill_candidates"][0])
        self.assertEqual(rep["backfill_candidates"][0]["phone"], "8700211443")

    def test_strip_pincode_from_address_prevents_duplicate_pincode(self) -> None:
        cleaned = strip_pincode_from_address("Plot 12, Alipur, Delhi - 110036,", "110036")
        self.assertEqual(cleaned, "Plot 12, Alipur, Delhi")
        addr = build_canonical_zoho_address(
            address="Plot 12, Alipur, Delhi 110036",
            pincode="110036",
            state="Delhi",
            phone="8860540793",
        )
        self.assertEqual(addr["address"], "Plot 12, Alipur, Delhi")
        self.assertEqual(addr["zip"], "110036")
        self.assertEqual(addr["country"], "India")

    def test_format_attention_with_phone(self) -> None:
        self.assertEqual(format_attention_with_phone("", "8860540793"), "Ph: 8860540793")
        self.assertEqual(
            format_attention_with_phone("Sandeep", "8660768941"),
            "Sandeep | Ph: 8660768941",
        )
        self.assertEqual(
            format_attention_with_phone("Sandeep | Ph: 8660768941", "8660768941"),
            "Sandeep | Ph: 8660768941",
        )

    def test_build_canonical_zoho_contact_payload_and_process_order(self) -> None:
        contact = build_canonical_zoho_contact_payload(
            customer_name="Sandeep",
            phone="8660768941",
            address="Plot 12, Alipur, Delhi 110036",
            pincode="110036",
            state="Delhi",
            email="sandeep@example.com",
            existing_attention="Sandeep",
        )
        self.assertEqual(contact["contact_name"], "Sandeep")
        self.assertEqual(contact["contact_type"], "customer")
        self.assertEqual(contact["customer_sub_type"], "individual")
        self.assertEqual(contact["gst_treatment"], "consumer")
        self.assertEqual(contact["place_of_contact"], "Delhi")
        self.assertEqual(contact["billing_address"]["zip"], "110036")
        self.assertEqual(contact["billing_address"]["address"], "Plot 12, Alipur, Delhi")
        self.assertEqual(contact["billing_address"]["attention"], "Sandeep | Ph: 8660768941")
        self.assertEqual(contact["shipping_address"]["zip"], "110036")
        self.assertEqual(len(contact["contact_persons"]), 1)
        self.assertEqual(contact["contact_persons"][0]["first_name"], "Sandeep")
        self.assertEqual(contact["contact_persons"][0]["phone"], "8660768941")
        self.assertEqual(contact["contact_persons"][0]["mobile"], "8660768941")
        self.assertEqual(contact["contact_persons"][0]["email"], "sandeep@example.com")
        self.assertTrue(contact["contact_persons"][0]["is_primary_contact"])

    def test_auditor_detects_duplicate_pincode_missing_attention_and_mirrors_shipping(self) -> None:
        from zoho_invoice_auditor import ZohoInvoiceAuditor

        invs = [
            {
                "invoice_id": "4024254000001525099",
                "invoice_number": "VQ/26-27/1100",
                "customer_id": "4024254000001046999",
                "customer_name": "Sandeep",
                "reference_number": "missing_in_ssot",
                "date": "2026-11-25",
                "status": "draft",
                "phone": "8660768941",
                "billing_address": {},
                "shipping_address": {
                    "address": "Plot 12, Alipur, Delhi 110036",
                    "zip": "110036",
                    "state": "Delhi",
                    "phone": "8660768941",
                    "attention": "",
                },
            }
        ]
        rep = ZohoInvoiceAuditor(store=self.store).audit_invoices(invs, "2026-04-01", "2026-11-25")
        self.assertEqual(rep["total_audited"], 1)
        self.assertEqual(rep["duplicate_pincode_count"], 1)
        self.assertEqual(rep["missing_attention_phone_count"], 1)
        self.assertEqual(rep["backfill_candidates_count"], 1)

        patch = rep["backfill_candidates"][0]
        self.assertEqual(patch["zip"], "110036")
        self.assertNotIn("zipcode", patch)
        self.assertEqual(patch["address"], "Plot 12, Alipur, Delhi")
        self.assertEqual(patch["attention"], "Ph: 8660768941")
        self.assertEqual(patch["billing_address"]["address"], "Plot 12, Alipur, Delhi")
        self.assertEqual(patch["billing_address"]["zip"], "110036")
        self.assertEqual(patch["shipping_address"]["address"], "Plot 12, Alipur, Delhi")
        self.assertEqual(patch["shipping_address"]["attention"], "Ph: 8660768941")

        # Also verify billing_address -> shipping_address mirroring when shipping_address is empty
        invs_mirror_sa = [
            {
                "invoice_id": "4024254000001525100",
                "invoice_number": "VQ/26-27/1101",
                "customer_id": "4024254000001046998",
                "customer_name": "Sandeep",
                "reference_number": "missing_in_ssot_2",
                "date": "2026-11-25",
                "status": "draft",
                "phone": "8660768941",
                "billing_address": {
                    "address": "Plot 12, Alipur, Delhi",
                    "zip": "110036",
                    "state": "Delhi",
                    "phone": "8660768941",
                    "attention": "Sandeep | Ph: 8660768941",
                },
                "shipping_address": {},
            }
        ]
        rep_sa = ZohoInvoiceAuditor(store=self.store).audit_invoices(
            invs_mirror_sa, "2026-04-01", "2026-11-25"
        )
        self.assertEqual(rep_sa["duplicate_pincode_count"], 0)
        self.assertEqual(rep_sa["missing_attention_phone_count"], 0)
        self.assertEqual(rep_sa["backfill_candidates_count"], 1)
        self.assertEqual(
            rep_sa["backfill_candidates"][0]["shipping_address"]["address"],
            "Plot 12, Alipur, Delhi",
        )
        self.assertEqual(
            rep_sa["backfill_candidates"][0]["shipping_address"]["zip"],
            "110036",
        )

    def test_auditor_none_fields_in_order_profile_and_invoice_do_not_crash(self) -> None:
        from zoho_invoice_auditor import ZohoInvoiceAuditor

        order = WhatsAppOrderRecord(
            order_id="ORD-NULL-001",
            raw_text="Order\nNull Profile\n9876543211\nTermiva 1x350=350\nTotal 350",
            normalized_text="Order Null Profile",
            customer_name="Null Profile",
            phone="9876543211",
            address="Sector 5, Gurgaon",
            pincode=None,
            goods_amount_paisa=35000,
            courier_amount_paisa=0,
            total_amount_paisa=35000,
            payment_mode="PREPAID",
            status="POSTED_SLACK",
        )
        self.store.save_order(order)
        self.store.upsert_customer_profile(
            CustomerProfile(
                phone="9876543211",
                customer_name="Null Profile",
                address="Sector 5, Gurgaon",
                pincode=None,
                city=None,
                state=None,
            )
        )

        invs = [
            {
                "invoice_id": "4024254000001525999",
                "invoice_number": "VQ/26-27/1199",
                "customer_id": "4024254000001046990",
                "customer_name": "Null Profile",
                "reference_number": "ORD-NULL-001",
                "date": "2026-11-25",
                "status": "draft",
                "phone": None,
                "billing_address": None,
                "shipping_address": None,
            }
        ]
        rep = ZohoInvoiceAuditor(store=self.store).audit_invoices(invs, "2026-04-01", "2026-11-25")
        self.assertEqual(rep["total_audited"], 1)
        self.assertEqual(rep["backfill_candidates_count"], 1)
        patch = rep["backfill_candidates"][0]
        self.assertEqual(patch["phone"], "9876543211")
        self.assertEqual(patch["address"], "Sector 5, Gurgaon")
        self.assertEqual(patch["zip"], "")


if __name__ == "__main__":
    unittest.main()
