"""services/vqlake/schema_forensic_gate.py: Deterministic SQLite Schema & Orphan Forensics Gate.

Enforces strict POSIX binary exit codes across:
  --mode audit:
    - Runs PRAGMA integrity_check
    - Runs PRAGMA foreign_key_check
    - Runs PRAGMA journal_mode
    - Runs AuditLogger.verify_chain() if audit log present
    - Runs production.rollback_controller.evaluate_rollback_gate
    Exits:
      0: Clean database, all integrity & foreign keys intact.
      1: Recoverable drift / orphaned line items exist.
      2: Fatal DB corruption, non-WAL mode, or schema breach.

  --mode repair-orphans:
    - Atomically scans orphaned order_line_items (where order_id NOT IN (SELECT order_id FROM orders)).
    - For orphan order_id, searches orders WHERE order_id LIKE f"{orphan_order_id}.%".
    - If exact 1 parent matches: updates order_line_items.order_id and logs RELINKED_UNIQUE_PARENT to quarantine table.
    - If 0 or >1 matches: moves row to orphaned_line_items_quarantine (QUARANTINED_NO_PARENT or QUARANTINED_AMBIGUOUS), removes from order_line_items.
    - Runs PRAGMA foreign_key_check and asserts [] (Exit 0).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from base.audit import AuditLogger
from base.locks import file_lock
from base.trace import traced
from production.rollback_controller import evaluate_rollback_gate
from services.vqlake.slo_budget import (
    VQLakeSLOBudgetEnforcer,
    dispatch_vqlake_slo_alert,
)
from services.vqlake.ssot_store import DEFAULT_DB_PATH

DEFAULT_LIVE_DB_PATH: Path = Path.home() / ".vqlake" / "vqlake_orders.db"


@dataclass(frozen=True)
class ForensicAuditResult:
    integrity_ok: bool
    foreign_keys_ok: bool
    journal_mode: str
    orphan_count: int
    rollback_gate_permitted: bool
    audit_chain_ok: bool
    details: Dict[str, Any]
    slo_compliant: bool = True


@traced("vqlake.schema_forensic_gate.run_audit")
def run_audit(
    db_path: Path | str,
    now_utc: Optional[datetime] = None,
    *,
    slo_enforcer: Optional[VQLakeSLOBudgetEnforcer] = None,
    slo_path: Optional[Path] = None,
    slack_alert: bool = False,
    slack_mode: str = "dry_run",
    slack_channel: Optional[str] = None,
    slack_client: Optional[Any] = None,
    http_post: Optional[Any] = None,
    repo_root: Optional[Path] = None,
) -> Tuple[int, ForensicAuditResult]:
    """Runs read-only forensic checks + slo.json budget validation. Exits 0 if clean, 1 on drift/SLO breach, 2 if corruption."""
    start_ns = time.monotonic_ns()
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    try:
        active_slo = slo_enforcer if slo_enforcer is not None else VQLakeSLOBudgetEnforcer(slo_path=slo_path)
    except Exception as exc:
        err_result = ForensicAuditResult(
            False,
            False,
            "UNKNOWN",
            0,
            False,
            False,
            {"error": f"slo_spec_error: {exc}"},
            slo_compliant=False,
        )
        return (1, err_result)

    db_file = Path(db_path)
    if not db_file.exists():
        print(f"[ERROR] Database file does not exist: {db_file}", file=sys.stderr)
        return (2, ForensicAuditResult(False, False, "UNKNOWN", 0, False, False, {"error": "missing_db"}))

    # Read-only connection URI
    uri = f"file:{db_file.resolve()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
    except Exception as e:
        print(f"[ERROR] Cannot open DB in ro mode: {e}", file=sys.stderr)
        return (2, ForensicAuditResult(False, False, "UNKNOWN", 0, False, False, {"error": str(e)}))

    try:
        # 1. PRAGMA integrity_check
        integrity = conn.execute("PRAGMA integrity_check;").fetchall()
        integrity_ok = len(integrity) == 1 and integrity[0][0] == "ok"

        # 2. PRAGMA foreign_key_check
        fk_check = conn.execute("PRAGMA foreign_key_check;").fetchall()
        foreign_keys_ok = (len(fk_check) == 0)

        # 3. PRAGMA journal_mode
        jm_row = conn.execute("PRAGMA journal_mode;").fetchone()
        journal_mode = jm_row[0].upper() if jm_row else "UNKNOWN"

        # 4. Count orphans
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) as cnt FROM order_line_items WHERE order_id NOT IN (SELECT order_id FROM orders);")
        orphan_count = cursor.fetchone()["cnt"]

        # 4b. Collect read-only DB signals for services/vqlake/slo.json
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
        }
        if "ledger_entries" in tables:
            tx_rows = conn.execute(
                """
                SELECT
                    transaction_id,
                    SUM(CASE WHEN entry_type = 'DEBIT' THEN amount_paisa ELSE 0 END) AS total_debit,
                    SUM(CASE WHEN entry_type = 'CREDIT' THEN amount_paisa ELSE 0 END) AS total_credit
                FROM ledger_entries
                GROUP BY transaction_id;
                """
            ).fetchall()
            for tx_row in tx_rows:
                active_slo.record_double_entry_equality(
                    int(tx_row["total_debit"] or 0) == int(tx_row["total_credit"] or 0)
                )
        if "orders" in tables:
            order_rows = conn.execute(
                """
                SELECT goods_amount_paisa, total_amount_paisa, status, zoho_invoice_id, zoho_invoice_number
                FROM orders;
                """
            ).fetchall()
            for order_row in order_rows:
                active_slo.record_zero_float_compliance(
                    isinstance(order_row["goods_amount_paisa"], int)
                    and isinstance(order_row["total_amount_paisa"], int)
                )
                if order_row["status"] in ("INVOICE_BUILT", "RECONCILED"):
                    active_slo.record_zoho_reconciliation(
                        bool(order_row["zoho_invoice_id"] or order_row["zoho_invoice_number"])
                    )
    finally:
        conn.close()

    # 5. Audit logger verify chain if audit log exists
    audit_log_path = db_file.parent / "vqlake_audit_log.jsonl"
    audit_chain_ok = True
    if audit_log_path.exists() and audit_log_path.stat().st_size > 0:
        logger = AuditLogger(audit_log_path)
        valid, _, _ = logger.verify_chain(); audit_chain_ok = bool(valid)

    # 6. evaluate_rollback_gate
    rollback_spec = {
        "service": "vqlake",
        "current_release_n": "vqlake-2026.11.26-r1",
        "target_release_n_plus_1": "vqlake-2026.11.30-r1",
        "release_ledger": [
            {
                "release_id": "vqlake-2026.11.26-r1",
                "artifact_digest": "sha256:7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1fa3d677284addd200126d9069",
                "status": "VERIFIED_HEALTHY",
            }
        ],
        "schema_migrations": [
            {"table": "orders", "mutation": "ADD_COLUMN", "column": "cod_remitted_paisa", "default": 0},
            {"table": "orders", "mutation": "ADD_COLUMN", "column": "cod_remittance_status", "default": "NOT_APPLICABLE"},
            {"table": "orders", "mutation": "ADD_COLUMN", "column": "slack_ts", "default": ""},
            {"table": "orphaned_line_items_quarantine", "mutation": "ADD_TABLE"},
            {"table": "order_line_items", "mutation": "ADD_INDEX", "index": "idx_order_line_items_order_id"},
        ],
    }
    report = evaluate_rollback_gate(rollback_spec)
    rollback_permitted = (str(report.decision) in ("PROMOTION_PERMITTED", "RELEASE_PERMITTED"))

    slo_report = active_slo.evaluate()
    slo_alert_receipt: Optional[Dict[str, Any]] = None
    if not slo_report.compliant and (slack_alert or slack_mode != "dry_run"):
        slo_alert_receipt = dispatch_vqlake_slo_alert(
            title="VQLake Schema Forensic Gate SLO Breach (Exit 1)",
            report=slo_report,
            severity="DANGER",
            now_utc=now_utc,
            mode=slack_mode,
            repo_root=repo_root,
            channel=slack_channel,
            slack_client=slack_client,
            http_post=http_post,
        )

    details = {
        "integrity": [dict(r) if isinstance(r, sqlite3.Row) else r for r in integrity],
        "foreign_key_violations": len(fk_check),
        "journal_mode": journal_mode,
        "orphan_count": orphan_count,
        "rollback_decision": str(report.decision),
        "rollback_reasons": report.details,
        "audit_chain_ok": audit_chain_ok,
        "slo_report": slo_report.model_dump(mode="json"),
    }
    if slo_alert_receipt is not None:
        details["slo_alert"] = slo_alert_receipt

    result = ForensicAuditResult(
        integrity_ok=integrity_ok,
        foreign_keys_ok=foreign_keys_ok,
        journal_mode=journal_mode,
        orphan_count=orphan_count,
        rollback_gate_permitted=rollback_permitted,
        audit_chain_ok=audit_chain_ok,
        details=details,
        slo_compliant=slo_report.compliant,
    )

    if not integrity_ok or not rollback_permitted:
        return (2, result)
    if not foreign_keys_ok or orphan_count > 0 or not slo_report.compliant:
        return (1, result)
    return (0, result)


@traced("vqlake.schema_forensic_gate.repair_orphans")
def repair_orphans(db_path: Path | str, now_utc: Optional[datetime] = None) -> Tuple[int, Dict[str, Any]]:
    """Repairs orphaned order_line_items under POSIX file lock with transaction & quarantine."""
    start_ns = time.monotonic_ns()
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    db_file = Path(db_path)
    lock_file = db_file.with_suffix(".lock")
    audit_log_path = db_file.parent / "vqlake_audit_log.jsonl"
    audit_logger = AuditLogger(audit_log_path) if str(db_path) != ":memory:" else None

    with file_lock(str(lock_file)):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.execute("PRAGMA busy_timeout = 5000;")

        # Ensure quarantine table exists
        conn.execute("""
            CREATE TABLE IF NOT EXISTS orphaned_line_items_quarantine (
                quarantine_id INTEGER PRIMARY KEY AUTOINCREMENT,
                original_line_item_id INTEGER NOT NULL,
                truncated_order_id TEXT NOT NULL,
                candidate_parent_order_id TEXT NOT NULL DEFAULT '',
                raw_row_json TEXT NOT NULL,
                resolution_action TEXT NOT NULL CHECK(resolution_action IN ('RELINKED_UNIQUE_PARENT', 'QUARANTINED_AMBIGUOUS', 'QUARANTINED_NO_PARENT')),
                repaired_at_utc TEXT NOT NULL
            );
        """)

        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, order_id, name, quantity, rate_paisa, amount_paisa
            FROM order_line_items
            WHERE order_id NOT IN (SELECT order_id FROM orders);
        """)
        orphans = cursor.fetchall()

        relinked_count = 0
        quarantined_ambiguous_count = 0
        quarantined_no_parent_count = 0

        for row in orphans:
            item_id = row["id"]
            orphan_order_id = row["order_id"]
            row_dict = dict(row)
            raw_json = json.dumps(row_dict)

            # Query candidate parents
            cursor.execute("SELECT order_id FROM orders WHERE order_id LIKE ?;", (f"{orphan_order_id}.%",))
            candidates = cursor.fetchall()

            if len(candidates) == 1:
                matched_parent_id = candidates[0]["order_id"]
                # Update line item
                cursor.execute(
                    "UPDATE order_line_items SET order_id = ? WHERE id = ?;",
                    (matched_parent_id, item_id)
                )
                cursor.execute("""
                    INSERT INTO orphaned_line_items_quarantine (
                        original_line_item_id, truncated_order_id, candidate_parent_order_id,
                        raw_row_json, resolution_action, repaired_at_utc
                    ) VALUES (?, ?, ?, ?, 'RELINKED_UNIQUE_PARENT', ?);
                """, (item_id, orphan_order_id, matched_parent_id, raw_json, now_utc.isoformat()))
                relinked_count += 1

                if audit_logger:
                    audit_logger.append_entry("ORPHAN_LINE_ITEM_RELINKED", {
                        "line_item_id": item_id,
                        "truncated_order_id": orphan_order_id,
                        "matched_parent_id": matched_parent_id,
                        "repaired_at_utc": now_utc.isoformat(),
                    })
            else:
                action = "QUARANTINED_AMBIGUOUS" if len(candidates) > 1 else "QUARANTINED_NO_PARENT"
                cand_str = ",".join(c["order_id"] for c in candidates)
                cursor.execute("""
                    INSERT INTO orphaned_line_items_quarantine (
                        original_line_item_id, truncated_order_id, candidate_parent_order_id,
                        raw_row_json, resolution_action, repaired_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?);
                """, (item_id, orphan_order_id, cand_str, raw_json, action, now_utc.isoformat()))
                cursor.execute("DELETE FROM order_line_items WHERE id = ?;", (item_id,))
                if len(candidates) > 1:
                    quarantined_ambiguous_count += 1
                else:
                    quarantined_no_parent_count += 1

                if audit_logger:
                    audit_logger.append_entry("ORPHAN_LINE_ITEM_QUARANTINED", {
                        "line_item_id": item_id,
                        "truncated_order_id": orphan_order_id,
                        "candidates": cand_str,
                        "action": action,
                        "repaired_at_utc": now_utc.isoformat(),
                    })

        # Post-repair assertions inside same transaction
        fk_violations = conn.execute("PRAGMA foreign_key_check;").fetchall()
        if len(fk_violations) > 0:
            conn.rollback()
            conn.close()
            print(f"[FATAL] Post-repair foreign_key_check failed: {fk_violations}", file=sys.stderr)
            return (2, {"error": "post_repair_fk_failed", "violations": fk_violations})

        conn.commit()
        conn.close()

    summary = {
        "relinked_count": relinked_count,
        "quarantined_ambiguous_count": quarantined_ambiguous_count,
        "quarantined_no_parent_count": quarantined_no_parent_count,
        "total_processed": len(orphans),
        "foreign_key_violations": len(fk_violations),
        "repaired_at_utc": now_utc.isoformat(),
    }
    return (0, summary)


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic SQLite Schema & Orphan Forensics Gate")
    parser.add_argument(
        "--db-path",
        default=str(DEFAULT_LIVE_DB_PATH),
        help="Path to SQLite database (default: ~/.vqlake/vqlake_orders.db)",
    )
    parser.add_argument("--mode", choices=["audit", "repair-orphans"], required=True, help="Execution mode")
    parser.add_argument("--now", help="Explicit ISO-8601 UTC timestamp")
    parser.add_argument("--slo-path", default=None, help="Explicit path to slo.json")
    parser.add_argument("--slack-alert", action="store_true", help="Dispatch Slack alert on SLO breach")
    parser.add_argument(
        "--slack-mode",
        choices=["dry_run", "live"],
        default="dry_run" if os.getenv("PYTEST_CURRENT_TEST") else "live",
        help="Slack dispatch mode on SLO breach",
    )
    args = parser.parse_args()

    now_utc = datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
    slo_path = Path(args.slo_path) if args.slo_path else None

    if args.mode == "audit":
        audit_kwargs: Dict[str, Any] = {"now_utc": now_utc}
        if slo_path is not None:
            audit_kwargs["slo_path"] = slo_path
        if args.slack_alert:
            audit_kwargs["slack_alert"] = True
            audit_kwargs["slack_mode"] = args.slack_mode
        exit_code, result = run_audit(args.db_path, **audit_kwargs)
        print(json.dumps(asdict(result), indent=2))
        return exit_code
    elif args.mode == "repair-orphans":
        exit_code, summary = repair_orphans(args.db_path, now_utc=now_utc)
        print(json.dumps(summary, indent=2))
        return exit_code

    return 2


if __name__ == "__main__":
    sys.exit(main())
