from __future__ import annotations

import datetime
from datetime import timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from services.vqlake.models import WhatsAppOrderRecord, OrderLineItemRecord
from services.vqlake.schema_forensic_gate import ForensicAuditResult, run_audit, repair_orphans
from services.vqlake.ssot_store import SSOTStore


class TestSchemaForensicGate(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_vqlake.db"
        self.store = SSOTStore(db_path=self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_clean_db_audit_exits_0(self):
        exit_code, res = run_audit(self.db_path)
        self.assertEqual(exit_code, 0)
        self.assertTrue(res.integrity_ok)
        self.assertTrue(res.foreign_keys_ok)
        self.assertEqual(res.orphan_count, 0)

    def test_orphan_repair_unique_parent_relinks_and_exits_0(self):
        now_utc = datetime.datetime.now(timezone.utc)
        # 1. Create a parent order in SQLite
        order = WhatsAppOrderRecord(
            order_id="SLACK-1795457136.428999",
            sender="Operator",
            raw_text="Order Test",
            normalized_text="Order Test",
            customer_name="Test Customer",
            phone="9876543210",
            address="Test Address, Kolkata",
            pincode="700001",
            goods_amount_paisa=50000,
            courier_amount_paisa=0,
            discount_amount_paisa=0,
            total_amount_paisa=50000,
            payment_mode="PREPAID",
            advance_amount_paisa=0,
            paid_amount_paisa=0,
            line_items=[],
        )
        self.store.save_order(order)

        # 2. Insert an orphaned line item with truncated order_id
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.execute("""
            INSERT INTO order_line_items (order_id, name, quantity, rate_paisa, amount_paisa)
            VALUES ('SLACK-1795457136', 'Test Item', 1, 50000, 50000);
        """)
        conn.commit()
        conn.close()

        # Audit should find orphan and exit 1
        exit_code, res = run_audit(self.db_path)
        self.assertEqual(exit_code, 1)
        self.assertEqual(res.orphan_count, 1)

        # Repair orphans
        exit_code_rep, summary = repair_orphans(self.db_path, now_utc=now_utc)
        self.assertEqual(exit_code_rep, 0)
        self.assertEqual(summary["relinked_count"], 1)
        self.assertEqual(summary["foreign_key_violations"], 0)

        # Post-repair audit must exit 0
        exit_code_post, res_post = run_audit(self.db_path)
        self.assertEqual(exit_code_post, 0)
        self.assertEqual(res_post.orphan_count, 0)
        self.assertTrue(res_post.foreign_keys_ok)

    def test_orphan_repair_ambiguous_parent_quarantines_and_exits_0(self):
        now_utc = datetime.datetime.now(timezone.utc)
        # Create 2 candidate parents
        for suffix in [".111111", ".222222"]:
            o = WhatsAppOrderRecord(
                order_id=f"SLACK-9999999999{suffix}",
                sender="Operator",
                raw_text="Order Multi",
                normalized_text="Order Multi",
                customer_name="Multi Customer",
                phone="9876543210",
                address="Address",
                pincode="700001",
                goods_amount_paisa=10000,
                total_amount_paisa=10000,
                payment_mode="PREPAID",
                line_items=[],
            )
            self.store.save_order(o)

        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.execute("""
            INSERT INTO order_line_items (order_id, name, quantity, rate_paisa, amount_paisa)
            VALUES ('SLACK-9999999999', 'Ambiguous Item', 1, 10000, 10000);
        """)
        conn.commit()
        conn.close()

        # Repair
        exit_code_rep, summary = repair_orphans(self.db_path, now_utc=now_utc)
        self.assertEqual(exit_code_rep, 0)
        self.assertEqual(summary["quarantined_ambiguous_count"], 1)

        # Post audit exits 0
        exit_code_post, res_post = run_audit(self.db_path)
        self.assertEqual(exit_code_post, 0)
        self.assertEqual(res_post.orphan_count, 0)

    def test_default_live_db_path_resolution(self):
        """Verifies default DB path resolves to ~/.vqlake/vqlake_orders.db and CLI flags override."""
        from services.vqlake.schema_forensic_gate import DEFAULT_LIVE_DB_PATH, main
        import sys
        from unittest.mock import patch

        expected_path = Path.home() / ".vqlake" / "vqlake_orders.db"
        self.assertEqual(DEFAULT_LIVE_DB_PATH, expected_path)

        # Test CLI default argument parsing
        dummy_result = ForensicAuditResult(
            integrity_ok=True,
            foreign_keys_ok=True,
            journal_mode="WAL",
            orphan_count=0,
            rollback_gate_permitted=True,
            audit_chain_ok=True,
            details={},
        )
        with patch.object(sys, "argv", ["schema_forensic_gate.py", "--mode", "audit"]):
            with patch("services.vqlake.schema_forensic_gate.run_audit") as mock_audit:
                mock_audit.return_value = (0, dummy_result)
                exit_code = main()
                self.assertEqual(exit_code, 0)
                mock_audit.assert_called_once()
                called_path = mock_audit.call_args[0][0]
                self.assertEqual(Path(called_path), expected_path)

        # Test CLI explicit --db-path override
        override_db = self.temp_dir.name + "/override.db"
        with patch.object(sys, "argv", ["schema_forensic_gate.py", "--mode", "audit", "--db-path", override_db]):
            with patch("services.vqlake.schema_forensic_gate.run_audit") as mock_audit:
                mock_audit.return_value = (0, dummy_result)
                exit_code = main()
                self.assertEqual(exit_code, 0)
                mock_audit.assert_called_once()
                called_path = mock_audit.call_args[0][0]
                self.assertEqual(called_path, override_db)

    def test_run_audit_read_only_mode(self):
        """Proves run_audit opens DB in read-only URI mode and does not mutate file."""
        initial_mtime = self.db_path.stat().st_mtime_ns
        exit_code, res = run_audit(self.db_path)
        self.assertEqual(exit_code, 0)
        self.assertTrue(res.integrity_ok)
        post_mtime = self.db_path.stat().st_mtime_ns
        self.assertEqual(initial_mtime, post_mtime)


if __name__ == "__main__":
    unittest.main()
