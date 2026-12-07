#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for services/vqlake Autonomous HELD Healer Loop."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch, MagicMock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.vqlake.models import CustomerProfile, WhatsAppOrderRecord, OrderLineItemRecord
from services.vqlake.pincode_resolver import PincodeResolver
from services.vqlake.sku_resolver import SKUResolver
from services.vqlake.whatsapp_daemon import SlackThreadWatchdog, WhatsAppNormalizer


class TestPincodeResolver(unittest.TestCase):

    def test_resolve_pincode_present(self):
        # 1. West Bengal
        res_wb = PincodeResolver.resolve(pincode="722101")
        self.assertEqual(res_wb["pincode"], "722101")
        self.assertEqual(res_wb["state"], "West Bengal")
        self.assertEqual(res_wb["state_code"], "19")
        self.assertEqual(res_wb["tax_type"], "IGST")

        # 2. Kerala
        res_kl = PincodeResolver.resolve(pincode="686662")
        self.assertEqual(res_kl["state"], "Kerala")
        self.assertEqual(res_kl["state_code"], "32")
        self.assertEqual(res_kl["tax_type"], "IGST")

        # 3. Delhi (Intra-state)
        res_dl = PincodeResolver.resolve(pincode="110017")
        self.assertEqual(res_dl["state"], "Delhi")
        self.assertEqual(res_dl["state_code"], "07")
        self.assertEqual(res_dl["tax_type"], "CGST_SGST")

    def test_extract_and_sanitize_corrupted_pincode(self):
        # Spaced digits
        text = "Delivery at Jaipur Rajasthan pin code 30 20 01 Ph 9414098765"
        pin = PincodeResolver.extract_pincode(text)
        self.assertEqual(pin, "302001")
        res = PincodeResolver.resolve(pincode=pin)
        self.assertEqual(res["state"], "Rajasthan")

    def test_resolve_city_fallback_when_pin_missing(self):
        # City given, PIN missing
        res = PincodeResolver.resolve(city="Ludhiana", state="Punjab")
        self.assertEqual(res["state"], "Punjab")
        self.assertEqual(res["state_code"], "03")
        self.assertEqual(res["pincode"], "141001")
        self.assertEqual(res["tax_type"], "IGST")


class TestSKUResolver(unittest.TestCase):

    def test_canonical_sku_matches(self):
        self.assertEqual(
            SKUResolver.canonicalize("Goldbond Testo 500"),
            "Test Blend 500 — Goldbond Labs"
        )
        self.assertEqual(
            SKUResolver.canonicalize("Napro 25pc"),
            "Naprophen 250mg"
        )
        self.assertEqual(
            SKUResolver.canonicalize("5 Amino1MQ"),
            "5 Amino1MQ — Goldbond Labs"
        )
        self.assertEqual(
            SKUResolver.canonicalize("Alpha AMP 3000"),
            "Alpha AMP 3000mg — PureTech Pharma"
        )

    def test_unknown_sku_returns_none(self):
        self.assertIsNone(SKUResolver.canonicalize("Completely Unknown Random Item 999"))


class TestAutonomousHeldHealer(unittest.TestCase):

    @patch.object(SlackThreadWatchdog, "_post_thread_reply")
    @patch("urllib.request.urlopen")
    def test_watchdog_auto_resolves_held_pincode(self, mock_urlopen, mock_reply):
        # Mock replies from Cloud Run bot showing Zoho HELD for Pincode
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "ok": True,
            "messages": [
                {"text": "Order\nAritra Midya\n8016182872"},
                {"text": ":warning: Zoho HELD — order C0AD21EQZQB:1795000000.000100. Sawal: Pincode missing ya State mismatch. Batayein kaun sa state?"},
            ],
        }).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_response
        mock_reply.return_value = True

        store = MagicMock()
        order = WhatsAppOrderRecord(
            order_id="ord_pincode_held_01",
            customer_name="Aritra Midya",
            phone="8016182872",
            raw_text="Aritra Midya Bankura 722101",
            normalized_text="Order Aritra Midya",
            address="Oasis residency, Bankura Sadar",
            pincode="722101",
            goods_amount_paisa=450000,
            courier_amount_paisa=0,
            total_amount_paisa=450000,
            payment_mode="PREPAID",
            slack_ts="1795000000.000100",
            status="POSTED_SLACK",
        )
        store.list_orders.return_value = [order]
        store.get_customer_profile.return_value = None

        resolved = SlackThreadWatchdog.check_and_resolve_threads(
            store,
            channel="C0AD21EQZQB",
            slack_token="mock_fake_token",
        )

        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["status"], "RESOLVED_HELD_PINCODE")
        self.assertIn("state: West Bengal", resolved[0]["reply"])
        mock_reply.assert_called_once()

    @patch.object(SlackThreadWatchdog, "_post_thread_reply")
    @patch("urllib.request.urlopen")
    def test_watchdog_auto_resolves_held_sku(self, mock_urlopen, mock_reply):
        # Mock replies from Cloud Run bot showing Zoho HELD for SKU mismatch
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "ok": True,
            "messages": [
                {"text": "Order\nJobin\n6238351658"},
                {"text": ":warning: Zoho HELD — order C0AD21EQZQB:1795000000.000200. Sawal: Item 'Napro 25pc' catalog me nahi mila. Correct SKU kaun sa hai?"},
            ],
        }).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_response
        mock_reply.return_value = True

        store = MagicMock()
        order = WhatsAppOrderRecord(
            order_id="ord_sku_held_01",
            customer_name="Jobin",
            phone="6238351658",
            raw_text="Jobin Napro 25pc",
            normalized_text="Order Jobin",
            address="Ernakulam",
            goods_amount_paisa=450000,
            courier_amount_paisa=0,
            total_amount_paisa=450000,
            payment_mode="PREPAID",
            slack_ts="1795000000.000200",
            status="POSTED_SLACK",
            line_items=[
                OrderLineItemRecord(name="Napro 25pc", quantity=1, rate_paisa=450000, amount_paisa=450000)
            ],
        )
        store.list_orders.return_value = [order]
        store.get_customer_profile.return_value = None

        resolved = SlackThreadWatchdog.check_and_resolve_threads(
            store,
            channel="C0AD21EQZQB",
            slack_token="mock_fake_token",
        )

        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["status"], "RESOLVED_HELD_SKU")
        self.assertEqual(resolved[0]["reply"], "sku: Naprophen 250mg")
        mock_reply.assert_called_once()

    def test_shasha_order_boundary_split_and_canonical_sku(self):
        raw = (
            "Order Shasha 7337455418 shashavali533@gmail.com "
            "Address:House no.76-97-263b City. Kurnool, Andhra Pradesh 518003 "
            "Landmark -VEEKAR SECTION COLONY Two Water Tanks  NAPROPHEN "
            "6 x 350 = 2100 Cash on delivery courier 350 zapp Total 2450  DTDC COD YOUR ORDER IS CONFIRMED."
        )
        norm = WhatsAppNormalizer.normalize(raw)
        lines = norm.splitlines()
        addr_line = next(l for l in lines if "House no" in l)
        self.assertNotIn("NAPROPHEN", addr_line)
        self.assertTrue(any("NAPROPHEN 6 x 350 = 2100" in l or "Naprophen 250mg 6 x 350 = 2100" in l for l in lines))

        order = WhatsAppNormalizer.to_order_record("ord_shasha_fixed", raw, norm)
        self.assertIsNotNone(order)
        self.assertEqual(len(order.line_items), 1)
        self.assertEqual(order.line_items[0].name, "Naprophen 250mg")
        self.assertEqual(order.line_items[0].quantity, 6)
        self.assertEqual(order.line_items[0].rate_paisa, 35000)
        self.assertEqual(order.line_items[0].amount_paisa, 210000)
        self.assertEqual(order.goods_amount_paisa, 210000)
        self.assertEqual(order.courier_amount_paisa, 35000)
        self.assertEqual(order.total_amount_paisa, 245000)
        self.assertEqual(order.payment_mode, "COD")


if __name__ == "__main__":
    unittest.main()
