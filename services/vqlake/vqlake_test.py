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


def test_vqlake_slo_json_pass_exit_0_and_breach_fail_closed_exit_1(
    tmp_path, monkeypatch
) -> None:
    import sqlite3
    from pathlib import Path
    from unittest.mock import patch

    from base.slo_budget import SLOBudgetExceededError
    from services.vqlake.circuit_breaker import (
        OutboundCircuitBreaker,
        run_slo_budget_gate,
    )
    from services.vqlake.schema_forensic_gate import run_audit
    from services.vqlake.slo_budget import VQLakeSLOBudgetEnforcer, load_slo_spec
    from services.vqlake.ssot_store import SSOTStore

    spec = load_slo_spec()
    assert spec.service == "vqlake"
    assert len(spec.slo_targets) == 3

    agents_dir = tmp_path / ".agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "slack_config.json").write_text(
        json.dumps({"channel_ids": {"vqlake": "C_VQLAKE_WATCHDOG"}}),
        encoding="utf-8",
    )

    # 1. Compliant SLO enforcer via circuit breaker & gate -> Exit 0
    enforcer_ok = VQLakeSLOBudgetEnforcer(spec=spec)
    enforcer_ok.record_double_entry_equality(True)
    enforcer_ok.record_zero_float_compliance(True)
    enforcer_ok.record_zoho_reconciliation(True)
    code_ok, report_ok, _ = run_slo_budget_gate(
        slo_enforcer=enforcer_ok, repo_root=tmp_path, mode="dry_run"
    )
    assert code_ok == 0
    assert report_ok.compliant is True
    assert report_ok.exit_code == 0

    # 2. Clean SQLite DB in schema_forensic_gate.run_audit -> Exit 0
    db_path = tmp_path / "vqlake_clean.db"
    SSOTStore(db_path=db_path)
    audit_code_ok, audit_res_ok = run_audit(db_path, repo_root=tmp_path)
    assert audit_code_ok == 0
    assert audit_res_ok.slo_compliant is True
    assert audit_res_ok.details["slo_report"]["compliant"] is True

    # 3. Circuit breaker SLO breach -> Exit 1 fail-closed + dynamic Slack alert via net.slack_master
    sent_calls = []

    def fake_post(url: str, payload: dict, headers: dict) -> dict:
        sent_calls.append((url, payload, headers))
        return {"ok": True, "ts": "1797000001.000200"}

    monkeypatch.setattr(
        "net.slack_master.get_master_tokens",
        lambda: {"bot_token": "test-vqlake-bot-token", "user_token": "", "app_token": ""},
    )

    enforcer_bad = VQLakeSLOBudgetEnforcer(spec=spec)
    enforcer_bad.record_double_entry_equality(False)
    cb = OutboundCircuitBreaker("vqlake_slo_cb", slo_enforcer=enforcer_bad)

    try:
        cb.execute(lambda: "should_not_run")
        raise AssertionError("Expected SLOBudgetExceededError on breached SLO")
    except SLOBudgetExceededError as exc:
        assert exc.exit_code == 1

    code_bad, report_bad, alert_bad = run_slo_budget_gate(
        slo_enforcer=enforcer_bad,
        circuit_breaker=cb,
        repo_root=tmp_path,
        mode="live",
        http_post=fake_post,
    )
    assert code_bad == 1
    assert report_bad.compliant is False
    assert "double_entry_ledger_integrity" in report_bad.breached_slos
    assert cb.state == "OPEN"
    assert len(sent_calls) == 1
    assert sent_calls[0][1]["channel"] == "C_VQLAKE_WATCHDOG"
    assert sent_calls[0][2]["Authorization"] == "Bearer test-vqlake-bot-token"
    assert alert_bad["status"] == "DISPATCHED"

    # 4. Schema forensic gate fails closed (Exit 1) on double-entry drift or SLO breach + Slack alert
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE ledger_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transaction_id TEXT NOT NULL,
            account_id TEXT NOT NULL,
            entry_type TEXT NOT NULL,
            amount_paisa INTEGER NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO ledger_entries (transaction_id, account_id, entry_type, amount_paisa) VALUES ('tx-bad', 'bank', 'DEBIT', 5000);"
    )
    conn.execute(
        "INSERT INTO ledger_entries (transaction_id, account_id, entry_type, amount_paisa) VALUES ('tx-bad', 'sales', 'CREDIT', 4000);"
    )
    conn.commit()
    conn.close()

    with patch(
        "net.slack_master.get_master_tokens",
        return_value={"bot_token": "test-vqlake-bot-token", "user_token": "", "app_token": ""},
    ):
        audit_code_bad, audit_res_bad = run_audit(
            db_path,
            repo_root=tmp_path,
            slack_alert=True,
            slack_mode="live",
            http_post=fake_post,
        )
    assert audit_code_bad == 1
    assert audit_res_bad.slo_compliant is False
    assert "double_entry_ledger_integrity" in audit_res_bad.details["slo_report"]["breached_slos"]
    assert len(sent_calls) == 2

    # 5. Missing explicit slo_path fails closed (Exit 1)
    code_missing, _, _ = run_slo_budget_gate(
        slo_path=Path(tmp_path) / "nonexistent_slo.json",
        repo_root=tmp_path,
        mode="dry_run",
    )
    assert code_missing == 1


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
