from __future__ import annotations
import time
from base.trace import traced
from contextlib import nullcontext
import sqlite3
import json
import logging
from typing import List, Dict, Any, Optional
from base.locks import file_lock
from services.vqlake.models import TransactionPayload, OutboxEvent, LedgerEntry

logger = logging.getLogger("vqlake.ledger")

class LedgerEngine:
    def __init__(self, db_path: str = ":memory:"):
        self.db_path = db_path
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        if self.db_path == ":memory:":
            if not hasattr(self, "_shared_mem_conn") or self._shared_mem_conn is None:
                self._shared_mem_conn = sqlite3.connect("file:memdb1?mode=memory&cache=shared", uri=True)
                self._shared_mem_conn.row_factory = sqlite3.Row
            return self._shared_mem_conn
        
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _init_db(self):
        conn = self._get_conn()
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        
        conn.execute("""
            CREATE TABLE IF NOT EXISTS transactions (
                transaction_id TEXT PRIMARY KEY,
                description TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS ledger_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                transaction_id TEXT NOT NULL,
                account_id TEXT NOT NULL,
                entry_type TEXT NOT NULL CHECK(entry_type IN ('DEBIT', 'CREDIT')),
                amount_paisa INTEGER NOT NULL CHECK(amount_paisa > 0),
                currency TEXT NOT NULL DEFAULT 'INR',
                FOREIGN KEY(transaction_id) REFERENCES transactions(transaction_id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS outbox_events (
                event_id TEXT PRIMARY KEY,
                aggregate_type TEXT NOT NULL,
                aggregate_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('PENDING', 'PUBLISHED', 'DLQ')),
                retry_count INTEGER NOT NULL DEFAULT 0,
                error_message TEXT
            )
        """)
        conn.commit()

    def _write_lock(self):
        """Returns POSIX file_lock for file-backed SQLite DBs, or a no-op context for :memory:."""
        if self.db_path != ":memory:":
            return file_lock(f"{self.db_path}.lock")
        return nullcontext()

    @traced("vqlake.ledger_engine.post_transaction")
    def post_transaction(self, payload: TransactionPayload, outbox_event: Optional[OutboxEvent] = None) -> bool:
        """Posts a balanced double-entry transaction and optionally writes to transactional outbox."""
        t0 = time.monotonic_ns()
        with self._write_lock():
            conn = self._get_conn()
            try:
                cursor = conn.cursor()
                cursor.execute("PRAGMA foreign_keys = ON;")
                cursor.execute(
                    "INSERT INTO transactions (transaction_id, description) VALUES (?, ?)",
                    (payload.transaction_id, payload.description)
                )

                for entry in payload.entries:
                    cursor.execute(
                        """
                        INSERT INTO ledger_entries (transaction_id, account_id, entry_type, amount_paisa, currency)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (payload.transaction_id, entry.account_id, entry.entry_type, entry.amount_paisa, entry.currency)
                    )

                if outbox_event:
                    cursor.execute(
                        """
                        INSERT INTO outbox_events (event_id, aggregate_type, aggregate_id, payload_json, status, retry_count, error_message)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            outbox_event.event_id,
                            outbox_event.aggregate_type,
                            outbox_event.aggregate_id,
                            outbox_event.payload_json,
                            outbox_event.status,
                            outbox_event.retry_count,
                            outbox_event.error_message
                        )
                    )

                conn.commit()
                return True
            except Exception as e:
                conn.rollback()
                logger.error(f"Failed to post transaction {payload.transaction_id}: {e}")
                raise

    @traced("vqlake.ledger_engine.process_outbox_batch")
    def process_outbox_batch(self, max_retries: int = 3) -> int:
        """Processes pending outbox events, moving poison pills to DLQ after max_retries."""
        t0 = time.monotonic_ns()
        with self._write_lock():
            processed = 0
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM outbox_events WHERE status = 'PENDING'")
            rows = cursor.fetchall()

            for row in rows:
                event_id = row["event_id"]
                retry_count = row["retry_count"]
                try:
                    data = json.loads(row["payload_json"]) if row["payload_json"] else None
                    if not data:
                        raise ValueError("Empty or invalid event payload")
                    
                    cursor.execute(
                        "UPDATE outbox_events SET status = 'PUBLISHED' WHERE event_id = ?",
                        (event_id,)
                    )
                    processed += 1
                except Exception as e:
                    new_retries = retry_count + 1
                    new_status = 'DLQ' if new_retries >= max_retries else 'PENDING'
                    cursor.execute(
                        """
                        UPDATE outbox_events 
                        SET retry_count = ?, status = ?, error_message = ? 
                        WHERE event_id = ?
                        """,
                        (new_retries, new_status, str(e), event_id)
                    )
            conn.commit()
            return processed

    def get_account_balance(self, account_id: str) -> int:
        """Computes net balance in paisa for an account (Debits - Credits for asset/normal debit balance)."""
        conn = self._get_conn()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT 
                SUM(CASE WHEN entry_type = 'DEBIT' THEN amount_paisa ELSE 0 END) as total_debit,
                SUM(CASE WHEN entry_type = 'CREDIT' THEN amount_paisa ELSE 0 END) as total_credit
            FROM ledger_entries
            WHERE account_id = ?
            """,
            (account_id,)
        )
        row = cursor.fetchone()
        debit = row["total_debit"] or 0
        credit = row["total_credit"] or 0
        return debit - credit


def verify_vqlake_schema_compatibility(
    migrations: List[Dict[str, Any]],
    current_release: str = "vqlake-2026.11.26-r1",
) -> Any:
    """Verifies that prospective schema migrations satisfy Google SRE N-1 compatibility."""
    from production.rollback_controller import evaluate_rollback_gate

    spec = {
        "service": "vqlake",
        "current_release_n": current_release,
        "target_release_n_plus_1": f"{current_release}.next",
        "release_ledger": [
            {
                "release_id": current_release,
                "artifact_digest": "sha256:7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1fa3d677284addd200126d9069",
                "status": "VERIFIED_HEALTHY",
            }
        ],
        "schema_migrations": migrations,
    }
    return evaluate_rollback_gate(spec)

