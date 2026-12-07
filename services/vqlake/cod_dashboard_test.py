# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests for Executive COD Dashboard and Telemetry API (--disable-socket)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from services.vqlake.cod_dashboard import (
    CODDashboardHandler,
    fetch_cod_truth_telemetry,
    format_inr,
    install_cod_dashboard_launchd_plist,
    render_cockpit_html,
    resolve_fy_month,
)
from services.vqlake.models import OrderLineItemRecord, WhatsAppOrderRecord
from services.vqlake.ssot_store import SSOTStore


class CODDashboardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.dir_path = Path(self.temp_dir.name)

        self.db_path = self.dir_path / "orders.db"
        self.store = SSOTStore(db_path=self.db_path)

        # Seed sample COD order
        item = OrderLineItemRecord(name="TestItem", quantity=1, rate_paisa=210000, amount_paisa=210000)
        norm_text = "\n".join([
            "Order",
            "Test Customer",
            "9876543210",
            "Delhi 110001",
            "TestItem 1pc x 2100 = 2100",
            "Total 2100",
            "Mode: COD",
        ])
        rec = WhatsAppOrderRecord(
            order_id="TEST-COD-001",
            sender="Operator",
            timestamp_str="2026-10-15 12:00:00",
            raw_text="Raw order text",
            normalized_text=norm_text,
            customer_name="Test Customer",
            phone="9876543210",
            address="Delhi 110001",
            pincode="110001",
            goods_amount_paisa=210000,
            courier_amount_paisa=0,
            total_amount_paisa=210000,
            payment_mode="COD",
            advance_amount_paisa=0,
            line_items=[item],
            courier_partner="DTDC",
            awb_number="7D12345678",
            shipment_status="ON_FLOOR_UNBOOKED",
        )
        self.store.save_order(rec)

    def test_format_inr(self) -> None:
        self.assertEqual(format_inr(0), "₹0")
        self.assertEqual(format_inr(10000), "₹100")
        self.assertEqual(format_inr(14365000), "₹1,43,650")
        self.assertEqual(format_inr(294505700), "₹29,45,057")

    def test_fetch_cod_truth_telemetry(self) -> None:
        telemetry = fetch_cod_truth_telemetry(db_path=self.db_path)
        kpi = telemetry["kpi_strip"]

        self.assertEqual(kpi["total_cod_orders"], 1)
        self.assertEqual(kpi["total_cod_dispatched_paisa"], 210000)
        self.assertEqual(kpi["formatted_total_cod_dispatched"], "₹2,100")

        # Check Pillar 19 PII Redaction
        raw_json = json.dumps(telemetry)
        self.assertNotIn("9876543210", raw_json)
        self.assertIn("******3210", raw_json)

    def test_render_cockpit_html(self) -> None:
        telemetry = fetch_cod_truth_telemetry(db_path=self.db_path)
        html = render_cockpit_html(telemetry)

        self.assertIn("VQLAKE · EXECUTIVE COD COCKPIT", html)
        self.assertIn("₹2,100", html)
        self.assertIn("DTDC Performance Split", html)
        self.assertIn("******3210", html)
        self.assertNotIn("9876543210", html)

    def test_resolve_fy_month(self) -> None:
        self.assertEqual(resolve_fy_month("2026-04-10 10:00:00"), "2026-04")
        self.assertEqual(resolve_fy_month("2026-11-24 03:07:47"), "2026-11")
        self.assertEqual(resolve_fy_month("15/09/2026"), "2026-09")
        self.assertEqual(resolve_fy_month("20/07/26 12:00:00"), "2026-07")
        self.assertEqual(resolve_fy_month(None, order_id="SLACK-1795005019.194989"), "2026-11")
        # Legacy time-only strings default to 2026-10
        self.assertEqual(resolve_fy_month("6:28 pm"), "2026-10")
        self.assertEqual(resolve_fy_month("11:15 am"), "2026-10")
        self.assertEqual(resolve_fy_month(None), "2026-10")

    def test_monthly_rollup_parity_zero_drift(self) -> None:
        telemetry = fetch_cod_truth_telemetry(db_path=self.db_path)
        kpi = telemetry["kpi_strip"]
        monthly = telemetry["monthly_ledger"]
        sum_orders = sum(m["order_count"] for m in monthly)
        sum_paisa = sum(m["total_cod_paisa"] for m in monthly)
        self.assertEqual(sum_orders, kpi["total_cod_orders"])
        self.assertEqual(sum_paisa, kpi["total_cod_dispatched_paisa"])
        self.assertEqual(sum_paisa - kpi["total_cod_dispatched_paisa"], 0)

    def test_install_launchd_plist_atomic_and_loopback(self) -> None:
        import plistlib

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            plist_file = tmp_path / "LaunchAgents" / "com.fde.vqlake.cod_dashboard.plist"
            log_dir = tmp_path / "logs"
            out = install_cod_dashboard_launchd_plist(
                plist_path=plist_file,
                repo_root="$HOME/Projects/FDE-Systems",
                python_executable="/opt/homebrew/bin/python3",
                host="127.0.0.1",
                port=8787,
                log_dir=log_dir,
            )
            self.assertEqual(out, plist_file)
            self.assertTrue(plist_file.exists())
            with open(plist_file, "rb") as f:
                data = plistlib.load(f)
            self.assertEqual(data["Label"], "com.fde.vqlake.cod_dashboard")
            self.assertTrue(data["RunAtLoad"])
            self.assertTrue(data["KeepAlive"])
            self.assertEqual(data["ThrottleInterval"], 5)
            self.assertIn("127.0.0.1", data["ProgramArguments"])
            self.assertIn("8787", data["ProgramArguments"])
            self.assertEqual(data["EnvironmentVariables"]["PYTHONPATH"], "$HOME/Projects/FDE-Systems")

    def test_healthz_and_cod_summary_handler_contract(self) -> None:
        import io
        import json

        class _FakeServer:
            server_address = ("127.0.0.1", 8787)

        class _TestableHandler(CODDashboardHandler):
            def __init__(self, path: str) -> None:
                self.path = path
                self.server = _FakeServer()
                self.wfile = io.BytesIO()
                self.headers_sent: list[tuple[str, str]] = []
                self.status_code = 0

            def send_response(self, code: int, message: str | None = None) -> None:
                self.status_code = code

            def send_header(self, keyword: str, value: str) -> None:
                self.headers_sent.append((keyword, value))

            def end_headers(self) -> None:
                pass

        h_health = _TestableHandler("/healthz")
        h_health.do_GET()
        self.assertEqual(h_health.status_code, 200)
        health_payload = json.loads(h_health.wfile.getvalue().decode("utf-8"))
        self.assertEqual(health_payload["status"], "ok")
        self.assertEqual(health_payload["host"], "127.0.0.1")
        self.assertEqual(health_payload["port"], 8787)

        telemetry = fetch_cod_truth_telemetry(db_path=self.db_path)
        self.assertIsInstance(telemetry["kpi_strip"]["total_cod_dispatched_paisa"], int)
        raw_json = json.dumps(telemetry)
        self.assertNotIn("9876543210", raw_json)


if __name__ == "__main__":
    unittest.main()
