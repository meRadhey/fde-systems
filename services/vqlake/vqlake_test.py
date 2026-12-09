import unittest
import json
import os
import tempfile
from services.vqlake.models import TransactionPayload, LedgerEntry, OutboxEvent, ZohoInvoice
from services.vqlake.ledger_engine import LedgerEngine
from services.vqlake.zoho_reconciler import ZohoReconciler

class TestVQLakeService(unittest.TestCase):
    def setUp(self):
        self.engine = LedgerEngine(":memory:")

    def test_balanced_transaction(self):
        payload = TransactionPayload(
            transaction_id="tx-001",
            description="Client Payment Received",
            entries=[
                LedgerEntry(account_id="bank", entry_type="DEBIT", amount_paisa=1180000),
                LedgerEntry(account_id="accounts_receivable", entry_type="CREDIT", amount_paisa=1180000)
            ]
        )
        success = self.engine.post_transaction(payload)
        self.assertTrue(success)
        self.assertEqual(self.engine.get_account_balance("bank"), 1180000)
        self.assertEqual(self.engine.get_account_balance("accounts_receivable"), -1180000)

    def test_imbalance_reject(self):
        with self.assertRaises(ValueError):
            TransactionPayload(
                transaction_id="tx-fail",
                description="Imbalanced Transaction",
                entries=[
                    LedgerEntry(account_id="bank", entry_type="DEBIT", amount_paisa=1000),
                    LedgerEntry(account_id="revenue", entry_type="CREDIT", amount_paisa=900)
                ]
            )

    def test_outbox_lifecycle(self):
        payload = TransactionPayload(
            transaction_id="tx-002",
            description="Outbox Test",
            entries=[
                LedgerEntry(account_id="cash", entry_type="DEBIT", amount_paisa=5000),
                LedgerEntry(account_id="sales", entry_type="CREDIT", amount_paisa=5000)
            ]
        )
        outbox = OutboxEvent(
            event_id="evt-001",
            aggregate_type="Ledger",
            aggregate_id="tx-002",
            payload_json=json.dumps({"status": "created"}),
            status="PENDING"
        )
        self.engine.post_transaction(payload, outbox_event=outbox)
        processed = self.engine.process_outbox_batch()
        self.assertEqual(processed, 1)

    def test_dlq_retry(self):
        outbox = OutboxEvent(
            event_id="evt-poison",
            aggregate_type="Ledger",
            aggregate_id="tx-poison",
            payload_json="{}",
            status="PENDING",
            retry_count=2
        )
        with self.engine._get_conn() as conn:
            conn.execute(
                """
                INSERT INTO outbox_events (event_id, aggregate_type, aggregate_id, payload_json, status, retry_count)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (outbox.event_id, outbox.aggregate_type, outbox.aggregate_id, outbox.payload_json, outbox.status, outbox.retry_count)
            )
            conn.commit()

        processed = self.engine.process_outbox_batch(max_retries=3)
        self.assertEqual(processed, 0)
        
        with self.engine._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT status, retry_count FROM outbox_events WHERE event_id = 'evt-poison'")
            row = cursor.fetchone()
            self.assertEqual(row["status"], "DLQ")
            self.assertEqual(row["retry_count"], 3)

    def test_zoho_reconciliation(self):
        fixture_path = os.path.join(
            os.path.dirname(__file__),
            "fixtures",
            "golden_zoho_invoices.json"
        )
        reconciler = ZohoReconciler(fixture_path)
        summary = reconciler.reconcile_totals()
        self.assertEqual(summary["invoice_count"], 2)
        self.assertEqual(summary["total_invoiced_paisa"], 1770000)
        self.assertEqual(summary["total_balance_paisa"], 590000)
        self.assertEqual(summary["fully_paid_count"], 1)
        forensic = reconciler.verify_forensic_invariants()
        self.assertTrue(forensic["passed"], f"Golden Zoho forensic check failed: {forensic['discrepancies']}")

    def test_file_backed_ledger_uses_file_lock(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "ledger.db")
            engine = LedgerEngine(db_path)
            payload = TransactionPayload(
                transaction_id="tx-file-001",
                description="File Lock Test",
                entries=[
                    LedgerEntry(account_id="bank", entry_type="DEBIT", amount_paisa=25000),
                    LedgerEntry(account_id="sales", entry_type="CREDIT", amount_paisa=25000),
                ],
            )
            outbox = OutboxEvent(
                event_id="evt-file-001",
                aggregate_type="Ledger",
                aggregate_id="tx-file-001",
                payload_json=json.dumps({"ok": True}),
                status="PENDING",
            )
            self.assertTrue(engine.post_transaction(payload, outbox_event=outbox))
            self.assertTrue(os.path.exists(f"{db_path}.lock"))
            self.assertEqual(engine.process_outbox_batch(), 1)
            self.assertEqual(engine.get_account_balance("bank"), 25000)

    def test_vqlake_rollback_schema_compatibility(self):
        from services.vqlake.ledger_engine import verify_vqlake_schema_compatibility

        # Non-destructive additive migration -> PASS
        valid_res = verify_vqlake_schema_compatibility(
            [{"operation": "ADD_COLUMN", "target": "ledger_entries.reconciliation_id"}]
        )
        self.assertTrue(valid_res.passed)
        self.assertEqual(valid_res.exit_code, 0)
        self.assertEqual(valid_res.decision, "PROMOTION_PERMITTED")

        # Destructive drop column migration -> BLOCKED (Exit 1)
        blocked_res = verify_vqlake_schema_compatibility(
            [{"operation": "DROP_COLUMN", "target": "ledger_entries.created_at"}]
        )
        self.assertFalse(blocked_res.passed)
        self.assertEqual(blocked_res.exit_code, 1)
        self.assertEqual(blocked_res.decision, "BLOCKED_DESTRUCTIVE_SCHEMA_MUTATION")


if __name__ == "__main__":
    unittest.main()



def test_vqlake_headless_cdp_bootstrap() -> None:
    from services.vqlake.cdp_bootstrap import ensure_headless_cdp

    captured = []
    ensure_headless_cdp(port=9222, runner=lambda cmd: captured.append(cmd))
    assert captured == [[
        "open",
        "-a",
        "Google Chrome",
        "--args",
        "--headless",
        "--remote-debugging-port=9222",
        "--user-data-dir=.citc/cdp_vqlake",
    ]]
