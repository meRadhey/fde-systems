#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Offline TDD & eval tests for SKUResolver + ssot_store.zoho_item_aliases."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.vqlake.models import OrderLineItemRecord, WhatsAppOrderRecord
from services.vqlake.sku_resolver import SKUResolver
from services.vqlake.ssot_store import SSOTStore
from services.vqlake.zoho_invoice_engine import ZohoInvoiceEngine


class TestSKUResolverAndSSOTAliases(unittest.TestCase):
    """Hermetic offline (--disable-socket) tests for SKU & zoho_item_aliases resolution."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.db_path = self.tmp_path / "test_vqlake_sku.db"
        self.catalog_path = self.tmp_path / "zoho_items_catalog.json"
        self.catalog_path.write_text(
            json.dumps({
                "organization_id": "60080222917",
                "items": [
                    {"item_id": "ZOHO_STIMUPIL_01", "name": "Stimupil — PSYCHOTROPICS INDIA LTD", "rate": 1200.0},
                    {"item_id": "ZOHO_TROIKKA_01", "name": "Troikka — TROIKAA PHARMACEUTICAL", "rate": 450.0},
                    {"item_id": "ZOHO_NAPROPHEN_01", "name": "Naprophen — MIRACALUS", "rate": 350.0},
                    {"item_id": "ZOHO_DECA_01", "name": "Deca 250mg — Russian Anabolic", "rate": 2300.0},
                    {"item_id": "ZOHO_TESTC_01", "name": "Test C 250 — Goldbond Labs", "rate": 2000.0},
                    {"item_id": "ZOHO_DBOL_01", "name": "Dianabol 10mg × 100 tabs — Goldbond Labs", "rate": 1500.0},
                    {"item_id": "ZOHO_TERMIVA_01", "name": "Termiva — VARENYAM HEALTHCARE", "rate": 350.0},
                    {"item_id": "ZOHO_COURIER_01", "name": "Shipping & Handling / Courier Charge", "rate": 350.0},
                ],
            }),
            encoding="utf-8",
        )
        self.store = SSOTStore(db_path=self.db_path)
        self.held_state_path = self.tmp_path / "zoho_held_notified.json"

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_positive_canonical_and_catalog_resolution_required_skus(self) -> None:
        """Positive (Exit 0): SKUResolver resolves all 8 target SKUs and variants."""
        cases = [
            ("Stimpul", "Stimupil — PSYCHOTROPICS INDIA LTD", "ZOHO_STIMUPIL_01", "Stimupil — PSYCHOTROPICS INDIA LTD"),
            ("Troika", "Troikka — TROIKAA PHARMACEUTICAL", "ZOHO_TROIKKA_01", "Troikka — TROIKAA PHARMACEUTICAL"),
            ("Naprophen 250mg", "Naprophen 250mg", "ZOHO_NAPROPHEN_01", "Naprophen — MIRACALUS"),
            ("deca-2300", "Deca 250mg — Russian Anabolic", "ZOHO_DECA_01", "Deca 250mg — Russian Anabolic"),
            ("Deca", "Deca 250mg — Russian Anabolic", "ZOHO_DECA_01", "Deca 250mg — Russian Anabolic"),
            ("test c-2000", "Test C 250 — Goldbond Labs", "ZOHO_TESTC_01", "Test C 250 — Goldbond Labs"),
            ("Test C", "Test C 250 — Goldbond Labs", "ZOHO_TESTC_01", "Test C 250 — Goldbond Labs"),
            ("Dbol", "Dianabol 10mg × 100 tabs — Goldbond Labs", "ZOHO_DBOL_01", "Dianabol 10mg × 100 tabs — Goldbond Labs"),
            ("1 pc Termin complimentary", "Termiva — VARENYAM HEALTHCARE", "ZOHO_TERMIVA_01", "Termiva — VARENYAM HEALTHCARE"),
            ("Termin", "Termiva — VARENYAM HEALTHCARE", "ZOHO_TERMIVA_01", "Termiva — VARENYAM HEALTHCARE"),
            ("Courier Charges", "Shipping & Handling / Courier Charge", "ZOHO_COURIER_01", "Shipping & Handling / Courier Charge"),
        ]
        for raw_name, expected_canon, expected_id, expected_zoho_name in cases:
            with self.subTest(raw_name=raw_name):
                self.assertEqual(SKUResolver.canonicalize(raw_name), expected_canon)
                item_id, zoho_name = SKUResolver.resolve_zoho_item(
                    raw_name, catalog_path=self.catalog_path
                )
                self.assertEqual(item_id, expected_id)
                self.assertEqual(zoho_name, expected_zoho_name)

    def test_positive_courier_charges_exact_catalog_fallback(self) -> None:
        """Positive (Exit 0): Courier Charges resolves even when catalog uses exact 'Courier Charges'."""
        alt_catalog = self.tmp_path / "alt_catalog.json"
        alt_catalog.write_text(
            json.dumps({
                "organization_id": "60080222917",
                "items": [
                    {"item_id": "ZOHO_COURIER_EXACT", "name": "Courier Charges", "rate": 350.0},
                ],
            }),
            encoding="utf-8",
        )
        item_id, zoho_name = SKUResolver.resolve_zoho_item("Courier Charges", catalog_path=alt_catalog)
        self.assertEqual(item_id, "ZOHO_COURIER_EXACT")
        self.assertEqual(zoho_name, "Courier Charges")

    def test_positive_ssot_store_zoho_item_aliases_wired(self) -> None:
        """Positive (Exit 0): SKUResolver consults zoho_item_aliases via store= and db_path=."""
        self.store.upsert_zoho_item_alias(
            raw_alias="Stimpul",
            zoho_item_id="ZOHO_ALIAS_STIMPUL",
            canonical_name="Stimupil — PSYCHOTROPICS INDIA LTD",
        )
        self.store.upsert_zoho_item_alias(
            raw_alias="Custom-Peptide-X",
            zoho_item_id="ZOHO_ALIAS_CUSTOM_X",
            canonical_name="Custom Peptide X",
        )
        self.store.upsert_zoho_item_alias(
            raw_alias="Courier Charges",
            zoho_item_id="ZOHO_ALIAS_COURIER",
            canonical_name="Courier Charges",
        )

        # Direct store= lookup takes precedence over catalog_path
        item_id, name = SKUResolver.resolve_zoho_item(
            "Stimpul", catalog_path=self.catalog_path, store=self.store
        )
        self.assertEqual((item_id, name), ("ZOHO_ALIAS_STIMPUL", "Stimupil — PSYCHOTROPICS INDIA LTD"))

        # db_path= lookup automatically queries zoho_item_aliases from ssot_store
        item_id_db, name_db = SKUResolver.resolve_zoho_item(
            "Custom-Peptide-X", catalog_path=self.catalog_path, db_path=self.db_path
        )
        self.assertEqual((item_id_db, name_db), ("ZOHO_ALIAS_CUSTOM_X", "Custom Peptide X"))

        item_id_cour, name_cour = SKUResolver.resolve_zoho_item(
            "Courier Charges", catalog_path=self.catalog_path, store=self.store
        )
        self.assertEqual((item_id_cour, name_cour), ("ZOHO_ALIAS_COURIER", "Courier Charges"))

        # canonicalize() also optionally consults zoho_item_aliases when store= is provided
        self.assertEqual(SKUResolver.canonicalize("Custom-Peptide-X", store=self.store), "Custom Peptide X")

    def test_positive_zoho_invoice_engine_resolves_all_skus_and_ssot_aliases(self) -> None:
        """Positive (Exit 0): ZohoInvoiceEngine builds 1:1 invoice using SKUResolver + ssot_store aliases."""
        self.store.upsert_zoho_item_alias(
            raw_alias="Stimpul-Special",
            zoho_item_id="ZOHO_STIMUPIL_01",
            canonical_name="Stimupil — PSYCHOTROPICS INDIA LTD",
        )
        order = WhatsAppOrderRecord(
            order_id="ORD-SKU-POSITIVE-01",
            raw_text="Order\nRohan Verma\n9876543210\nDelhi 110017",
            normalized_text="Order Rohan Verma",
            customer_name="Rohan Verma",
            phone="9876543210",
            address="B-14 Saket, New Delhi 110017",
            pincode="110017",
            goods_amount_paisa=935000,
            courier_amount_paisa=35000,
            total_amount_paisa=970000,
            payment_mode="PREPAID",
            paid_to="PayZapp",
            courier_type="PORTER",
            status="POSTED_SLACK",
            slack_ts="1795000001.123456",
            slack_channel="C0AD21EQZQB",
            line_items=[
                OrderLineItemRecord(name="Stimpul-Special", quantity=1, rate_paisa=120000, amount_paisa=120000),
                OrderLineItemRecord(name="Troika", quantity=1, rate_paisa=45000, amount_paisa=45000),
                OrderLineItemRecord(name="Naprophen 250mg", quantity=1, rate_paisa=35000, amount_paisa=35000),
                OrderLineItemRecord(name="deca-2300", quantity=1, rate_paisa=230000, amount_paisa=230000),
                OrderLineItemRecord(name="test c-2000", quantity=1, rate_paisa=200000, amount_paisa=200000),
                OrderLineItemRecord(name="Dbol", quantity=1, rate_paisa=150000, amount_paisa=150000),
                OrderLineItemRecord(name="1 pc Termin complimentary", quantity=1, rate_paisa=0, amount_paisa=0),
                OrderLineItemRecord(name="Courier Charges", quantity=1, rate_paisa=35000, amount_paisa=35000),
            ],
        )
        self.store.save_order(order)

        zoho_calls = []
        slack_posts = []
        engine = ZohoInvoiceEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            zoho_invoice_creator=lambda payload: zoho_calls.append(payload) or {"invoice_id": "ZINV-SKU-1", "invoice_number": "VQ/26-27/99"},
            slack_thread_poster=lambda ch, ts, text, blocks=None: slack_posts.append((ch, ts, text, blocks)) or True,
            held_state_path=self.held_state_path,
        )
        res = engine.process_order(order)
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["status"], "INVOICE_BUILT")
        self.assertEqual(len(zoho_calls), 1)
        resolved_ids = [li["item_id"] for li in zoho_calls[0]["line_items"]]
        self.assertEqual(
            resolved_ids,
            [
                "ZOHO_STIMUPIL_01",
                "ZOHO_TROIKKA_01",
                "ZOHO_NAPROPHEN_01",
                "ZOHO_DECA_01",
                "ZOHO_TESTC_01",
                "ZOHO_DBOL_01",
                "ZOHO_TERMIVA_01",
                "ZOHO_COURIER_01",
            ],
        )

    def test_negative_unknown_unmapped_sku_fails_closed_zoho_held(self) -> None:
        """Negative (Exit 1): Unknown unmapped SKU returns None and triggers Zoho HELD without API call."""
        unknown = "Unmapped Mystery Compound Z99"
        self.assertIsNone(SKUResolver.canonicalize(unknown, store=self.store))
        self.assertEqual(
            SKUResolver.resolve_zoho_item(unknown, catalog_path=self.catalog_path, store=self.store),
            (None, None),
        )

        order = WhatsAppOrderRecord(
            order_id="ORD-SKU-HELD-01",
            raw_text="Order\nTest User\n9876543210\nDelhi 110017",
            normalized_text="Order Test User",
            customer_name="Test User",
            phone="9876543210",
            address="B-14 Saket, New Delhi 110017",
            pincode="110017",
            goods_amount_paisa=250000,
            courier_amount_paisa=0,
            total_amount_paisa=250000,
            payment_mode="PREPAID",
            paid_to="PayZapp",
            courier_type="PORTER",
            status="POSTED_SLACK",
            slack_ts="1795000002.123456",
            slack_channel="C0AD21EQZQB",
            line_items=[
                OrderLineItemRecord(name=unknown, quantity=1, rate_paisa=250000, amount_paisa=250000),
            ],
        )
        self.store.save_order(order)

        zoho_calls = []
        slack_posts = []
        engine = ZohoInvoiceEngine(
            store=self.store,
            catalog_path=self.catalog_path,
            zoho_invoice_creator=lambda payload: zoho_calls.append(payload) or {},
            slack_thread_poster=lambda ch, ts, text, blocks=None: slack_posts.append((ch, ts, text, blocks)) or True,
            held_state_path=self.held_state_path,
        )
        res = engine.process_order(order)
        self.assertEqual(res["exit_code"], 1)
        self.assertEqual(res["status"], "HELD")
        self.assertEqual(res["unmapped_items"], [unknown])
        self.assertEqual(len(zoho_calls), 0, "Unmapped SKU must fail closed and never call Zoho API")
        self.assertEqual(len(slack_posts), 1)
        self.assertIn(unknown, slack_posts[0][2])


if __name__ == "__main__":
    unittest.main()
