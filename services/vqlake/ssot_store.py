from __future__ import annotations
from datetime import datetime, timezone
#!/usr/bin/env python3
from base.trace import traced
import time
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/ssot_store.py
Transactional SQLite Single Source of Truth (SSOT) Store.
Enforces Single-Writer POSIX file lock (fcntl), WAL mode, and strict relational integrity.
Captures live WhatsApp order payloads, tracks Slack dispatch, and records Zoho reconciliation state.
"""


import contextlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Dict, Generator, List, Optional, Tuple

from base.audit import AuditLogger
from base.locks import file_lock
from services.vqlake.models import (
    BankTransaction,
    CustomerProfile,
    CourierSheetEntry,
    OrderLineItemRecord,
    ParcelDispatchPhoto,
    ReconciliationMatch,
    SyncOutboxRecord,
    WhatsAppOrderRecord,
)
import uuid

logger = logging.getLogger("vqlake.ssot_store")

DEFAULT_DB_PATH = Path.home() / ".vqlake" / "vqlake_orders.db"


class SSOTStore:
    """Thread-safe and process-safe SQLite SSOT engine."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH):
        self.db_path = Path(db_path)
        self.lock_path = self.db_path.with_suffix(".lock")
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self.audit_log_path = self.db_path.parent / "vqlake_audit_log.jsonl"
            if not self.audit_log_path.exists():
                self.audit_log_path.touch()
            self.audit_logger: Optional[AuditLogger] = AuditLogger(self.audit_log_path)
        else:
            self.audit_log_path = None
            self.audit_logger = None
        self._init_db()

    @contextlib.contextmanager
    def _file_lock(self) -> Generator[None, None, None]:
        """POSIX single-writer lock for concurrency protection."""
        if str(self.db_path) == ":memory:":
            yield
            return

        # Deterministic retry loop to wait out transient lock contention from background daemons
        deadline = time.monotonic() + 15.0
        while True:
            try:
                with file_lock(str(self.lock_path)):
                    yield
                    return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    @contextlib.contextmanager
    def _get_connection(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        try:
            yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        """Initializes tables and indexes."""
        with self._file_lock():
            with self._get_connection() as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS orders (
                        order_id TEXT PRIMARY KEY,
                        sender TEXT NOT NULL DEFAULT 'Operator',
                        timestamp_str TEXT NOT NULL DEFAULT '',
                        raw_text TEXT NOT NULL,
                        normalized_text TEXT NOT NULL,
                        customer_name TEXT NOT NULL,
                        phone TEXT NOT NULL,
                        email TEXT,
                        address TEXT NOT NULL,
                        pincode TEXT,
                        goods_amount_paisa INTEGER NOT NULL CHECK(goods_amount_paisa >= 0),
                        courier_amount_paisa INTEGER NOT NULL DEFAULT 0 CHECK(courier_amount_paisa >= 0),
                        previous_pending_paisa INTEGER NOT NULL DEFAULT 0 CHECK(previous_pending_paisa >= 0),
                        discount_amount_paisa INTEGER NOT NULL DEFAULT 0 CHECK(discount_amount_paisa >= 0),
                        total_amount_paisa INTEGER NOT NULL CHECK(total_amount_paisa > 0),
                        payment_mode TEXT NOT NULL CHECK(payment_mode IN ('PREPAID', 'COD')),
                        advance_amount_paisa INTEGER NOT NULL DEFAULT 0 CHECK(advance_amount_paisa >= 0),
                        paid_amount_paisa INTEGER NOT NULL DEFAULT 0 CHECK(paid_amount_paisa >= 0),
                        paid_to TEXT,
                        courier_type TEXT,
                        landmark TEXT,
                        delivery_instructions TEXT,
                        sync_outbox TEXT NOT NULL DEFAULT 'PENDING',
                        status TEXT NOT NULL DEFAULT 'INGESTED' CHECK(status IN ('INGESTED', 'POSTED_SLACK', 'HELD', 'INVOICE_BUILT', 'RECONCILED', 'FAILED')),
                        slack_ts TEXT,
                        slack_channel TEXT,
                        zoho_invoice_id TEXT,
                        zoho_invoice_number TEXT,
                        reconciliation_id TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS order_line_items (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        order_id TEXT NOT NULL,
                        name TEXT NOT NULL,
                        quantity INTEGER NOT NULL CHECK(quantity > 0),
                        rate_paisa INTEGER NOT NULL CHECK(rate_paisa >= 0),
                        amount_paisa INTEGER NOT NULL CHECK(amount_paisa >= 0),
                        FOREIGN KEY(order_id) REFERENCES orders(order_id) ON DELETE CASCADE
                    );
                """)

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS bank_transactions (
                        transaction_id TEXT PRIMARY KEY,
                        bank_account TEXT NOT NULL,
                        date TEXT NOT NULL,
                        amount_paisa INTEGER NOT NULL CHECK(amount_paisa > 0),
                        transaction_type TEXT NOT NULL DEFAULT 'CREDIT' CHECK(transaction_type IN ('CREDIT', 'DEBIT')),
                        reference_number TEXT,
                        description TEXT,
                        status TEXT NOT NULL DEFAULT 'UNMATCHED' CHECK(status IN ('UNMATCHED', 'MATCHED', 'RECONCILED')),
                        matched_order_id TEXT,
                        occurred_at TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY(matched_order_id) REFERENCES orders(order_id)
                    );
                """)

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS reconciliation_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        order_id TEXT NOT NULL,
                        transaction_id TEXT NOT NULL,
                        customer_name TEXT NOT NULL,
                        amount_paisa INTEGER NOT NULL,
                        bank_account TEXT NOT NULL,
                        match_type TEXT NOT NULL,
                        confidence_score REAL NOT NULL,
                        notes TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY(order_id) REFERENCES orders(order_id),
                        FOREIGN KEY(transaction_id) REFERENCES bank_transactions(transaction_id)
                    );
                """)

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS customer_profiles (
                        phone TEXT PRIMARY KEY,
                        customer_name TEXT NOT NULL,
                        aliases_json TEXT NOT NULL DEFAULT '[]',
                        address TEXT NOT NULL,
                        pincode TEXT,
                        city TEXT,
                        state TEXT,
                        email TEXT,
                        preferred_carrier TEXT NOT NULL DEFAULT 'Trackon',
                        preferred_bank TEXT NOT NULL DEFAULT 'PayZapp',
                        payment_mode TEXT NOT NULL DEFAULT 'PREPAID' CHECK(payment_mode IN ('PREPAID', 'COD')),
                        order_count INTEGER NOT NULL DEFAULT 1 CHECK(order_count >= 1),
                        last_order_id TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)

                conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_phone ON orders(phone);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_bank_tx_status ON bank_transactions(status);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_bank_tx_amount ON bank_transactions(amount_paisa);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_cust_profiles_name ON customer_profiles(customer_name);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_order_line_items_order_id ON order_line_items(order_id);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_reconciliation_log_order_id ON reconciliation_log(order_id);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_reconciliation_log_transaction_id ON reconciliation_log(transaction_id);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_slack_ts ON orders(slack_ts);")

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
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS cod_remittance_log (
                        order_id TEXT NOT NULL,
                        transaction_id TEXT NOT NULL,
                        amount_paisa INTEGER NOT NULL,
                        recorded_at TEXT NOT NULL,
                        PRIMARY KEY (order_id, transaction_id)
                    );
                """)
                try:
                    conn.execute("ALTER TABLE orders ADD COLUMN discount_amount_paisa INTEGER NOT NULL DEFAULT 0;")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE orders ADD COLUMN paid_amount_paisa INTEGER NOT NULL DEFAULT 0;")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE orders ADD COLUMN courier_partner TEXT NOT NULL DEFAULT 'UNKNOWN';")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE orders ADD COLUMN awb_number TEXT;")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE orders ADD COLUMN shipment_status TEXT NOT NULL DEFAULT 'PENDING_DISPATCH';")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE orders ADD COLUMN cod_remitted_paisa INTEGER NOT NULL DEFAULT 0;")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE orders ADD COLUMN cod_lost_paisa INTEGER NOT NULL DEFAULT 0;")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE orders ADD COLUMN cod_remittance_status TEXT NOT NULL DEFAULT 'NOT_APPLICABLE';")
                except sqlite3.OperationalError:
                    pass
                order_cols = {str(c["name"]) for c in conn.execute("PRAGMA table_info(orders);").fetchall()}
                for col_name, col_ddl in (
                    ("previous_pending_paisa", "INTEGER NOT NULL DEFAULT 0"),
                    ("landmark", "TEXT"),
                    ("delivery_instructions", "TEXT"),
                    ("sync_outbox", "TEXT NOT NULL DEFAULT 'PENDING'"),
                ):
                    if col_name not in order_cols:
                        conn.execute(f"ALTER TABLE orders ADD COLUMN {col_name} {col_ddl};")

                bank_cols = {str(c["name"]) for c in conn.execute("PRAGMA table_info(bank_transactions);").fetchall()}
                if "occurred_at" not in bank_cols:
                    conn.execute("ALTER TABLE bank_transactions ADD COLUMN occurred_at TEXT;")

                # Idempotent legacy constraint migration (allows HELD status, 0-paisa goods/items)
                ord_ddl_row = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='orders';"
                ).fetchone()
                ord_ddl = str(ord_ddl_row["sql"] or "") if ord_ddl_row else ""
                if ord_ddl and ("'HELD'" not in ord_ddl or "goods_amount_paisa > 0" in ord_ddl):
                    cols_info = conn.execute("PRAGMA table_info(orders);").fetchall()
                    existing_cols = [str(c["name"]) for c in cols_info]
                    new_col_defs = []
                    for c in cols_info:
                        cname = str(c["name"])
                        ctype = str(c["type"] or "TEXT")
                        dflt = f" DEFAULT {c['dflt_value']}" if c["dflt_value"] is not None else ""
                        notnull = " NOT NULL" if c["notnull"] else ""
                        if cname == "order_id":
                            new_col_defs.append("order_id TEXT PRIMARY KEY")
                        elif cname == "goods_amount_paisa":
                            new_col_defs.append("goods_amount_paisa INTEGER NOT NULL CHECK(goods_amount_paisa >= 0)")
                        elif cname == "status":
                            new_col_defs.append(
                                "status TEXT NOT NULL DEFAULT 'INGESTED' CHECK(status IN ('INGESTED', 'POSTED_SLACK', 'HELD', 'INVOICE_BUILT', 'RECONCILED', 'FAILED'))"
                            )
                        else:
                            new_col_defs.append(f"{cname} {ctype}{notnull}{dflt}")
                    cols_csv = ", ".join(existing_cols)
                    conn.execute("PRAGMA foreign_keys = OFF;")
                    conn.execute(f"CREATE TABLE orders_v2_mig ({', '.join(new_col_defs)});")
                    conn.execute(f"INSERT INTO orders_v2_mig ({cols_csv}) SELECT {cols_csv} FROM orders;")
                    conn.execute("ALTER TABLE orders RENAME TO orders_legacy_mig;")
                    conn.execute("ALTER TABLE orders_v2_mig RENAME TO orders;")
                    conn.execute("DROP TABLE orders_legacy_mig;")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_phone ON orders(phone);")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_slack_ts ON orders(slack_ts);")
                    conn.execute("PRAGMA foreign_keys = ON;")

                li_ddl_row = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='order_line_items';"
                ).fetchone()
                li_ddl = str(li_ddl_row["sql"] or "") if li_ddl_row else ""
                if li_ddl and ("rate_paisa > 0" in li_ddl or "amount_paisa > 0" in li_ddl):
                    conn.execute("PRAGMA foreign_keys = OFF;")
                    conn.execute("""
                        CREATE TABLE order_line_items_v2_mig (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            order_id TEXT NOT NULL,
                            name TEXT NOT NULL,
                            quantity INTEGER NOT NULL CHECK(quantity > 0),
                            rate_paisa INTEGER NOT NULL CHECK(rate_paisa >= 0),
                            amount_paisa INTEGER NOT NULL CHECK(amount_paisa >= 0),
                            FOREIGN KEY(order_id) REFERENCES orders(order_id) ON DELETE CASCADE
                        );
                    """)
                    conn.execute("""
                        INSERT INTO order_line_items_v2_mig (id, order_id, name, quantity, rate_paisa, amount_paisa)
                        SELECT id, order_id, name, quantity, rate_paisa, amount_paisa FROM order_line_items;
                    """)
                    conn.execute("ALTER TABLE order_line_items RENAME TO order_line_items_legacy_mig;")
                    conn.execute("ALTER TABLE order_line_items_v2_mig RENAME TO order_line_items;")
                    conn.execute("DROP TABLE order_line_items_legacy_mig;")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_order_line_items_order_id ON order_line_items(order_id);")
                    conn.execute("PRAGMA foreign_keys = ON;")

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS sync_outbox (
                        outbox_id TEXT PRIMARY KEY,
                        order_id TEXT NOT NULL,
                        target_system TEXT NOT NULL CHECK(target_system IN ('SQLITE', 'SLACK', 'ZOHO_BOOKS')),
                        payload_json TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING', 'SYNCED', 'HELD', 'FAILED', 'DLQ')),
                        retry_count INTEGER NOT NULL DEFAULT 0 CHECK(retry_count >= 0),
                        error_message TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY(order_id) REFERENCES orders(order_id) ON DELETE CASCADE
                    );
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_outbox_order ON sync_outbox(order_id);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_outbox_status ON sync_outbox(status);")

                conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_awb ON orders(awb_number);")

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS parcel_dispatch_photos (
                        photo_sha256 TEXT PRIMARY KEY,
                        group_name TEXT,
                        capture_stage TEXT CHECK(capture_stage IN ('PRE_BOOKING_LABEL', 'POST_BOOKING_STICKER')),
                        customer_name TEXT,
                        phone TEXT,
                        pincode TEXT,
                        courier_partner TEXT,
                        awb_number TEXT,
                        cod_amount_paisa INTEGER NOT NULL DEFAULT 0,
                        matched_order_id TEXT,
                        paired_photo_sha256 TEXT,
                        raw_ocr_text TEXT,
                        ingested_at TEXT NOT NULL
                    );
                """)

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS courier_sheet_entries (
                        awb_number TEXT PRIMARY KEY,
                        dispatch_date TEXT,
                        courier_partner TEXT,
                        customer_name TEXT,
                        destination TEXT,
                        cod_amount_paisa INTEGER NOT NULL DEFAULT 0,
                        delivery_status TEXT NOT NULL DEFAULT 'DISPATCHED' CHECK(delivery_status IN ('DISPATCHED', 'DELIVERED', 'RTO', 'LOST', 'REMITTED')),
                        source_sha256 TEXT NOT NULL,
                        matched_order_id TEXT,
                        ingested_at TEXT NOT NULL
                    );
                """)

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS vendor_profiles (
                        vendor_id TEXT PRIMARY KEY,
                        vendor_name TEXT NOT NULL,
                        aliases_json TEXT NOT NULL DEFAULT '[]',
                        gstin TEXT,
                        phone TEXT,
                        email TEXT,
                        payment_terms TEXT NOT NULL DEFAULT 'NET_15',
                        default_category TEXT NOT NULL DEFAULT 'RAW_MATERIAL_INVENTORY',
                        last_po_id TEXT,
                        po_count INTEGER NOT NULL DEFAULT 0 CHECK(po_count >= 0),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS purchase_orders (
                        po_id TEXT PRIMARY KEY,
                        vendor_id TEXT NOT NULL,
                        vendor_name TEXT NOT NULL,
                        zoho_po_id TEXT,
                        zoho_po_number TEXT,
                        zoho_order_id TEXT,
                        bill_id TEXT,
                        bill_number TEXT,
                        total_amount_paisa INTEGER NOT NULL CHECK(total_amount_paisa > 0),
                        status TEXT NOT NULL DEFAULT 'DRAFT' CHECK(status IN (
                            'DRAFT', 'SENT', 'CONVERTED_TO_ORDER', 'PENDING_RECEIPT',
                            'RECEIVED_VERIFIED', 'DISCREPANCY_HOLD', 'PAID_RECONCILED', 'HELD_UNMAPPED_ITEM'
                        )),
                        slack_ts TEXT,
                        slack_channel TEXT,
                        source TEXT NOT NULL DEFAULT 'MANUAL',
                        notes TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS po_line_items (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        po_id TEXT NOT NULL,
                        raw_name TEXT NOT NULL,
                        canonical_name TEXT NOT NULL,
                        zoho_item_id TEXT NOT NULL,
                        quantity INTEGER NOT NULL CHECK(quantity > 0),
                        rate_paisa INTEGER NOT NULL CHECK(rate_paisa > 0),
                        amount_paisa INTEGER NOT NULL CHECK(amount_paisa > 0),
                        received_quantity INTEGER NOT NULL DEFAULT 0 CHECK(received_quantity >= 0),
                        FOREIGN KEY(po_id) REFERENCES purchase_orders(po_id) ON DELETE CASCADE
                    );
                """)

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS zoho_item_aliases (
                        alias_key TEXT PRIMARY KEY,
                        raw_alias TEXT NOT NULL,
                        zoho_item_id TEXT NOT NULL,
                        canonical_name TEXT NOT NULL,
                        vendor_id TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS bills_and_payments (
                        bill_id TEXT PRIMARY KEY,
                        po_id TEXT,
                        vendor_id TEXT NOT NULL,
                        vendor_name TEXT NOT NULL,
                        bill_number TEXT NOT NULL,
                        zoho_bill_id TEXT,
                        zoho_payment_id TEXT,
                        amount_paisa INTEGER NOT NULL CHECK(amount_paisa > 0),
                        paid_amount_paisa INTEGER NOT NULL DEFAULT 0 CHECK(paid_amount_paisa >= 0),
                        utr TEXT,
                        payment_mode TEXT,
                        ledger_category TEXT NOT NULL DEFAULT 'RAW_MATERIAL_INVENTORY',
                        matched_bank_tx_id TEXT,
                        status TEXT NOT NULL DEFAULT 'BILL_CREATED' CHECK(status IN (
                            'BILL_CREATED', 'PENDING_PAYMENT', 'PAID_RECONCILED',
                            'DISCREPANCY_HOLD', 'REJECTED_DUPLICATE_UTR'
                        )),
                        source_image_sha256 TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS expenses_ledger (
                        expense_id TEXT PRIMARY KEY,
                        source TEXT NOT NULL CHECK(source IN ('IMESSAGE', 'EMAIL', 'PAYMENT_SCREENSHOT', 'MANUAL')),
                        source_hash TEXT NOT NULL UNIQUE,
                        vendor_or_merchant TEXT NOT NULL,
                        ledger_category TEXT NOT NULL,
                        amount_paisa INTEGER NOT NULL CHECK(amount_paisa > 0),
                        utr TEXT,
                        expense_date TEXT NOT NULL,
                        description TEXT,
                        po_id TEXT,
                        bill_id TEXT,
                        matched_bank_tx_id TEXT,
                        status TEXT NOT NULL DEFAULT 'RECORDED' CHECK(status IN ('RECORDED', 'RECONCILED', 'REJECTED')),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)

                conn.execute("CREATE INDEX IF NOT EXISTS idx_po_vendor_id ON purchase_orders(vendor_id);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_po_status ON purchase_orders(status);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_po_line_items_po_id ON po_line_items(po_id);")
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_bills_payments_utr ON bills_and_payments(utr) WHERE utr IS NOT NULL AND utr != '';")
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_expenses_ledger_utr ON expenses_ledger(utr) WHERE utr IS NOT NULL AND utr != '';")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_expenses_ledger_cat ON expenses_ledger(ledger_category);")
                conn.commit()

    @traced("vqlake.ssot_store.save_order")
    def save_order(self, order: WhatsAppOrderRecord) -> bool:
        """Inserts or updates an order and its line items transactionally."""
        start_ns = time.monotonic_ns()
        if not (0 <= order.advance_amount_paisa <= order.total_amount_paisa):
            raise ValueError(
                f"advance_amount_paisa ({order.advance_amount_paisa}) must be between 0 and total_amount_paisa ({order.total_amount_paisa})"
            )
        if not (0 <= order.paid_amount_paisa <= order.total_amount_paisa):
            raise ValueError(
                f"paid_amount_paisa ({order.paid_amount_paisa}) must be between 0 and total_amount_paisa ({order.total_amount_paisa})"
            )
        if order.payment_mode == "PREPAID" and order.advance_amount_paisa not in (0, order.total_amount_paisa):
            raise ValueError(
                f"PREPAID order advance_amount_paisa ({order.advance_amount_paisa}) must be 0 or total_amount_paisa ({order.total_amount_paisa})"
            )

        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                if order.slack_ts and order.slack_ts.strip():
                    cursor.execute(
                        "SELECT order_id FROM orders WHERE slack_ts = ? AND order_id != ?;",
                        (order.slack_ts.strip(), order.order_id)
                    )
                    dup = cursor.fetchone()
                    if dup:
                        raise ValueError(
                            f"Duplicate order with slack_ts {order.slack_ts} already exists: {dup['order_id']}"
                        )
                cursor.execute("""
                    INSERT INTO orders (
                        order_id, sender, timestamp_str, raw_text, normalized_text,
                        customer_name, phone, email, address, pincode,
                        goods_amount_paisa, courier_amount_paisa, previous_pending_paisa,
                        discount_amount_paisa, total_amount_paisa,
                        payment_mode, advance_amount_paisa, paid_amount_paisa, paid_to, courier_type,
                        courier_partner, awb_number, shipment_status, cod_remitted_paisa, cod_lost_paisa,
                        cod_remittance_status, landmark, delivery_instructions, sync_outbox,
                        status, slack_ts, slack_channel, zoho_invoice_id, zoho_invoice_number,
                        reconciliation_id, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP
                    )
                    ON CONFLICT(order_id) DO UPDATE SET
                        normalized_text = excluded.normalized_text,
                        address = excluded.address,
                        pincode = COALESCE(excluded.pincode, orders.pincode),
                        previous_pending_paisa = excluded.previous_pending_paisa,
                        discount_amount_paisa = excluded.discount_amount_paisa,
                        paid_amount_paisa = MAX(orders.paid_amount_paisa, excluded.paid_amount_paisa),
                        landmark = COALESCE(excluded.landmark, orders.landmark),
                        delivery_instructions = COALESCE(excluded.delivery_instructions, orders.delivery_instructions),
                        sync_outbox = excluded.sync_outbox,
                        status = excluded.status,
                        courier_partner = CASE WHEN excluded.courier_partner != 'UNKNOWN' THEN excluded.courier_partner ELSE orders.courier_partner END,
                        awb_number = COALESCE(excluded.awb_number, orders.awb_number),
                        shipment_status = CASE WHEN excluded.shipment_status != 'PENDING_DISPATCH' THEN excluded.shipment_status ELSE orders.shipment_status END,
                        cod_remitted_paisa = MAX(orders.cod_remitted_paisa, excluded.cod_remitted_paisa),
                        cod_lost_paisa = MAX(orders.cod_lost_paisa, excluded.cod_lost_paisa),
                        cod_remittance_status = CASE WHEN excluded.cod_remittance_status != 'NOT_APPLICABLE' THEN excluded.cod_remittance_status ELSE orders.cod_remittance_status END,
                        slack_ts = COALESCE(excluded.slack_ts, orders.slack_ts),
                        slack_channel = COALESCE(excluded.slack_channel, orders.slack_channel),
                        zoho_invoice_id = COALESCE(excluded.zoho_invoice_id, orders.zoho_invoice_id),
                        zoho_invoice_number = COALESCE(excluded.zoho_invoice_number, orders.zoho_invoice_number),
                        reconciliation_id = COALESCE(excluded.reconciliation_id, orders.reconciliation_id),
                        updated_at = CURRENT_TIMESTAMP;
                """, (
                    order.order_id, order.sender, order.timestamp_str, order.raw_text,
                    order.normalized_text, order.customer_name, order.phone, order.email,
                    order.address, order.pincode, order.goods_amount_paisa,
                    order.courier_amount_paisa, getattr(order, "previous_pending_paisa", 0),
                    order.discount_amount_paisa, order.total_amount_paisa,
                    order.payment_mode, order.advance_amount_paisa, order.paid_amount_paisa, order.paid_to,
                    order.courier_type, getattr(order, "courier_partner", "UNKNOWN"), getattr(order, "awb_number", None),
                    getattr(order, "shipment_status", "PENDING_DISPATCH"), getattr(order, "cod_remitted_paisa", 0),
                    getattr(order, "cod_lost_paisa", 0), getattr(order, "cod_remittance_status", "NOT_APPLICABLE"),
                    getattr(order, "landmark", None), getattr(order, "delivery_instructions", None),
                    getattr(order, "sync_outbox", "PENDING"),
                    order.status, order.slack_ts, order.slack_channel,
                    order.zoho_invoice_id, order.zoho_invoice_number, order.reconciliation_id
                ))

                # Re-insert line items
                cursor.execute("DELETE FROM order_line_items WHERE order_id = ?;", (order.order_id,))
                for item in order.line_items:
                    cursor.execute("""
                        INSERT INTO order_line_items (order_id, name, quantity, rate_paisa, amount_paisa)
                        VALUES (?, ?, ?, ?, ?);
                    """, (order.order_id, item.name, item.quantity, item.rate_paisa, item.amount_paisa))

                conn.commit()
                if self.audit_logger:
                    self.audit_logger.append_entry("ORDER_SAVED", {
                        "order_id": order.order_id,
                        "customer_name": order.customer_name,
                        "total_amount_paisa": order.total_amount_paisa,
                        "status": order.status,
                    })
                return True

    def get_order(self, order_id: str) -> Optional[WhatsAppOrderRecord]:
        """Retrieves order with associated line items."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM orders WHERE order_id = ?;", (order_id,))
            row = cursor.fetchone()
            if not row:
                return None

            cursor.execute("SELECT * FROM order_line_items WHERE order_id = ?;", (order_id,))
            items = [
                OrderLineItemRecord(
                    name=i["name"],
                    quantity=i["quantity"],
                    rate_paisa=i["rate_paisa"],
                    amount_paisa=i["amount_paisa"],
                )
                for i in cursor.fetchall()
            ]

            data = dict(row)
            data.pop("created_at", None)
            data.pop("updated_at", None)
            data.pop("rto_returned_paisa", None)
            data["line_items"] = items
            return WhatsAppOrderRecord(**data)

    def update_order_status(
        self,
        order_id: str,
        status: str,
        slack_ts: Optional[str] = None,
        slack_channel: Optional[str] = None,
        zoho_invoice_id: Optional[str] = None,
        zoho_invoice_number: Optional[str] = None,
        reconciliation_id: Optional[str] = None,
        sync_outbox: Optional[str] = None,
    ) -> bool:
        """Updates lifecycle status and external foreign keys."""
        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    UPDATE orders SET
                        status = ?,
                        slack_ts = COALESCE(?, slack_ts),
                        slack_channel = COALESCE(?, slack_channel),
                        zoho_invoice_id = COALESCE(?, zoho_invoice_id),
                        zoho_invoice_number = COALESCE(?, zoho_invoice_number),
                        reconciliation_id = COALESCE(?, reconciliation_id),
                        sync_outbox = COALESCE(?, sync_outbox),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE order_id = ?;
                """, (status, slack_ts, slack_channel, zoho_invoice_id, zoho_invoice_number, reconciliation_id, sync_outbox, order_id))
                conn.commit()
                return cursor.rowcount > 0

    def list_orders(self, status: Optional[str] = None, limit: Optional[int] = 100) -> List[WhatsAppOrderRecord]:
        """Lists orders by status filter."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if limit is not None and limit > 0:
                if status:
                    cursor.execute("SELECT order_id FROM orders WHERE status = ? ORDER BY created_at DESC LIMIT ?;", (status, limit))
                else:
                    cursor.execute("SELECT order_id FROM orders ORDER BY created_at DESC LIMIT ?;", (limit,))
            else:
                if status:
                    cursor.execute("SELECT order_id FROM orders WHERE status = ? ORDER BY created_at DESC;", (status,))
                else:
                    cursor.execute("SELECT order_id FROM orders ORDER BY created_at DESC;")
            order_ids = [r["order_id"] for r in cursor.fetchall()]

        return [ord for oid in order_ids if (ord := self.get_order(oid)) is not None]

    def save_bank_transaction(self, tx: BankTransaction) -> bool:
        """Inserts or updates bank transaction."""
        with self._file_lock():
            with self._get_connection() as conn:
                conn.execute("""
                    INSERT INTO bank_transactions (
                        transaction_id, bank_account, date, amount_paisa,
                        transaction_type, reference_number, description, status, occurred_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(transaction_id) DO UPDATE SET
                        status = excluded.status,
                        occurred_at = COALESCE(excluded.occurred_at, bank_transactions.occurred_at);
                """, (
                    tx.transaction_id, tx.bank_account, tx.date, tx.amount_paisa,
                    tx.transaction_type, tx.reference_number, tx.description, tx.status, tx.occurred_at
                ))
                conn.commit()
                return True

    def list_bank_transactions(self, status: Optional[str] = None) -> List[BankTransaction]:
        """Lists bank transactions."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if status:
                cursor.execute("SELECT * FROM bank_transactions WHERE status = ? ORDER BY date DESC;", (status,))
            else:
                cursor.execute("SELECT * FROM bank_transactions ORDER BY date DESC;")
            return [
                BankTransaction(
                    transaction_id=r["transaction_id"],
                    bank_account=r["bank_account"],
                    date=r["date"],
                    amount_paisa=r["amount_paisa"],
                    transaction_type=r["transaction_type"],
                    reference_number=r["reference_number"],
                    description=r["description"],
                    status=r["status"],
                    occurred_at=r["occurred_at"] if "occurred_at" in r.keys() else None,
                )
                for r in cursor.fetchall()
            ]

    def claim_bank_transaction(
        self,
        transaction_id: str,
        order_id: str,
        now_utc: Optional[datetime] = None,
    ) -> bool:
        """Atomically claims an UNMATCHED bank transaction for an order (Pillar 16 / Anti-Fraud).

        Guarantees single-claim semantic: Only succeeds if status == 'UNMATCHED'
        and matched_order_id IS NULL or empty.
        """
        if now_utc is None:
            now_utc = datetime.now(timezone.utc)
        iso_now = now_utc.isoformat()

        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    UPDATE bank_transactions
                    SET status = 'MATCHED',
                        matched_order_id = ?
                    WHERE transaction_id = ?
                      AND status = 'UNMATCHED'
                      AND (matched_order_id IS NULL OR matched_order_id = '');
                """, (order_id, transaction_id))
                rows_updated = cursor.rowcount
                conn.commit()

                if rows_updated > 0:
                    if self.audit_logger:
                        self.audit_logger.append_entry("BANK_TX_CLAIMED", {
                            "transaction_id": transaction_id,
                            "order_id": order_id,
                            "claimed_at": iso_now,
                        })
                    return True
                return False

    def record_reconciliation(self, match: ReconciliationMatch) -> bool:
        """Atomically marks order and transaction as RECONCILED and logs the match."""
        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT INTO reconciliation_log (
                        order_id, transaction_id, customer_name, amount_paisa,
                        bank_account, match_type, confidence_score, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """, (
                    match.order_id, match.transaction_id, match.customer_name,
                    match.amount_paisa, match.bank_account, match.match_type,
                    match.confidence_score, match.notes
                ))

                cursor.execute("""
                    UPDATE orders SET
                        status = 'RECONCILED',
                        paid_amount_paisa = MAX(paid_amount_paisa, ?),
                        reconciliation_id = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE order_id = ?;
                """, (match.amount_paisa, match.transaction_id, match.order_id))

                cursor.execute("""
                    UPDATE bank_transactions SET
                        status = 'RECONCILED',
                        matched_order_id = ?
                    WHERE transaction_id = ?;
                """, (match.order_id, match.transaction_id))

                conn.commit()
                if self.audit_logger:
                    self.audit_logger.append_entry("RECONCILIATION_MATCHED", {
                        "order_id": match.order_id,
                        "transaction_id": match.transaction_id,
                        "amount_paisa": match.amount_paisa,
                        "match_type": match.match_type,
                    })
                return True

    def has_reconciliation_entry(self, order_id: str, transaction_id: str) -> bool:
        """Returns True if (order_id, transaction_id) was already applied in reconciliation_log or bank_transactions."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM reconciliation_log WHERE order_id = ? AND transaction_id = ? LIMIT 1;",
                (order_id, transaction_id),
            )
            if cursor.fetchone():
                return True
            cursor.execute(
                "SELECT 1 FROM bank_transactions WHERE transaction_id = ? AND status = 'RECONCILED' AND matched_order_id = ? LIMIT 1;",
                (transaction_id, order_id),
            )
            return cursor.fetchone() is not None

    @traced("vqlake.ssot_store.record_partial_or_full_payment")
    def record_partial_or_full_payment(
        self, match: ReconciliationMatch
    ) -> Tuple[int, int, bool]:
        """Records partial or full payment atomically and idempotently. Returns (new_paid_paisa, total_paisa, is_full)."""
        start_ns = time.monotonic_ns()
        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT total_amount_paisa, advance_amount_paisa, payment_mode, paid_amount_paisa, status FROM orders WHERE order_id = ?;",
                    (match.order_id,),
                )
                row = cursor.fetchone()
                if not row:
                    return (0, 0, False)

                tot_paisa = int(row["total_amount_paisa"])
                target_paisa = (
                    tot_paisa
                    if row["payment_mode"] == "PREPAID"
                    else int(row["advance_amount_paisa"])
                )
                prev_paid = int(row["paid_amount_paisa"] or 0)

                # Idempotency guard: replay of same (order_id, transaction_id) must not double-count
                cursor.execute(
                    "SELECT 1 FROM reconciliation_log WHERE order_id = ? AND transaction_id = ? LIMIT 1;",
                    (match.order_id, match.transaction_id),
                )
                already_logged = cursor.fetchone() is not None
                cursor.execute(
                    "SELECT status, matched_order_id FROM bank_transactions WHERE transaction_id = ? LIMIT 1;",
                    (match.transaction_id,),
                )
                tx_row = cursor.fetchone()
                if tx_row and tx_row["status"] == "RECONCILED":
                    if tx_row["matched_order_id"] == match.order_id:
                        return (prev_paid, target_paisa, prev_paid >= target_paisa)
                    raise ValueError(
                        f"Bank transaction {match.transaction_id} already reconciled to {tx_row['matched_order_id']}"
                    )
                if already_logged:
                    return (prev_paid, target_paisa, prev_paid >= target_paisa)

                new_paid = prev_paid + int(match.amount_paisa)
                if new_paid > tot_paisa:
                    raise ValueError(
                        f"Payment would exceed total amount: new_paid ({new_paid}) > total_amount_paisa ({tot_paisa}) for order {match.order_id}"
                    )
                is_full = new_paid >= target_paisa
                new_status = "RECONCILED" if is_full else row["status"]

                cursor.execute("""
                    INSERT INTO reconciliation_log (
                        order_id, transaction_id, customer_name, amount_paisa,
                        bank_account, match_type, confidence_score, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """, (
                    match.order_id, match.transaction_id, match.customer_name,
                    match.amount_paisa, match.bank_account, match.match_type,
                    match.confidence_score, match.notes
                ))

                cursor.execute("""
                    UPDATE orders SET
                        paid_amount_paisa = ?,
                        status = ?,
                        reconciliation_id = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE order_id = ?;
                """, (new_paid, new_status, match.transaction_id, match.order_id))

                cursor.execute("""
                    UPDATE bank_transactions SET
                        status = 'RECONCILED',
                        matched_order_id = ?
                    WHERE transaction_id = ?;
                """, (match.order_id, match.transaction_id))

                conn.commit()
                return (new_paid, target_paisa, is_full)


    @traced("vqlake.ssot_store.record_cod_remittance")
    def record_cod_remittance(
        self, order_id: str, transaction_id: str, amount_paisa: int, now_utc: datetime
    ) -> bool:
        """Records COD courier remittance idempotently under POSIX file lock with audit log and strict bounds."""
        start_ns = time.monotonic_ns()
        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT total_amount_paisa, advance_amount_paisa, payment_mode, cod_remitted_paisa, cod_remittance_status FROM orders WHERE order_id = ?;",
                    (order_id,),
                )
                row = cursor.fetchone()
                if not row:
                    raise ValueError(f"Order not found: {order_id}")
                if row["payment_mode"] != "COD":
                    raise ValueError(f"Order {order_id} is not a COD order (payment_mode={row['payment_mode']})")

                # Idempotency guard: replay of same (order_id, transaction_id) returns True cleanly
                cursor.execute(
                    "SELECT 1 FROM cod_remittance_log WHERE order_id = ? AND transaction_id = ? LIMIT 1;",
                    (order_id, transaction_id),
                )
                if cursor.fetchone() is not None:
                    return True
                cursor.execute(
                    "SELECT status, matched_order_id FROM bank_transactions WHERE transaction_id = ? LIMIT 1;",
                    (transaction_id,),
                )
                tx_row = cursor.fetchone()
                if tx_row and tx_row["status"] == "RECONCILED":
                    if tx_row["matched_order_id"] == order_id:
                        return True
                    raise ValueError(
                        f"Bank transaction {transaction_id} already reconciled to {tx_row['matched_order_id']}"
                    )

                tot_paisa = int(row["total_amount_paisa"])
                adv_paisa = int(row["advance_amount_paisa"] or 0)
                max_cod_remittance = tot_paisa - adv_paisa
                prev_remitted = int(row["cod_remitted_paisa"] or 0)
                new_remitted = prev_remitted + amount_paisa

                if new_remitted > max_cod_remittance:
                    raise ValueError(
                        f"COD remittance exceeds pending COD balance: new_remitted ({new_remitted}) > max_allowed ({max_cod_remittance}) for order {order_id}"
                    )

                new_status = "REMITTED" if new_remitted == max_cod_remittance else "PARTIAL_REMITTED"

                cursor.execute("""
                    INSERT INTO cod_remittance_log (order_id, transaction_id, amount_paisa, recorded_at)
                    VALUES (?, ?, ?, ?);
                """, (order_id, transaction_id, amount_paisa, now_utc.isoformat()))

                cursor.execute("""
                    UPDATE orders SET
                        cod_remitted_paisa = ?,
                        cod_remittance_status = ?,
                        updated_at = ?
                    WHERE order_id = ?;
                """, (new_remitted, new_status, now_utc.isoformat(), order_id))

                cursor.execute("""
                    UPDATE bank_transactions SET
                        status = 'RECONCILED',
                        matched_order_id = ?
                    WHERE transaction_id = ?;
                """, (order_id, transaction_id))

                conn.commit()

                if self.audit_logger:
                    self.audit_logger.append_entry("COD_REMITTANCE_MATCHED", {
                        "order_id": order_id,
                        "transaction_id": transaction_id,
                        "amount_paisa": amount_paisa,
                        "total_cod_remitted_paisa": new_remitted,
                        "cod_remittance_status": new_status,
                        "timestamp_utc": now_utc.isoformat(),
                    })
                return True

    def upsert_customer_profile(self, profile: CustomerProfile) -> bool:
        """Upserts a verified customer profile with aliases and preferred defaults."""
        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT INTO customer_profiles (
                        phone, customer_name, aliases_json, address, pincode,
                        city, state, email, preferred_carrier, preferred_bank,
                        payment_mode, order_count, last_order_id, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP
                    )
                    ON CONFLICT(phone) DO UPDATE SET
                        customer_name = excluded.customer_name,
                        aliases_json = excluded.aliases_json,
                        address = CASE WHEN LENGTH(excluded.address) > 10 THEN excluded.address ELSE customer_profiles.address END,
                        pincode = COALESCE(excluded.pincode, customer_profiles.pincode),
                        city = COALESCE(excluded.city, customer_profiles.city),
                        state = COALESCE(excluded.state, customer_profiles.state),
                        email = COALESCE(excluded.email, customer_profiles.email),
                        preferred_carrier = excluded.preferred_carrier,
                        preferred_bank = excluded.preferred_bank,
                        payment_mode = excluded.payment_mode,
                        order_count = customer_profiles.order_count + 1,
                        last_order_id = COALESCE(excluded.last_order_id, customer_profiles.last_order_id),
                        updated_at = CURRENT_TIMESTAMP;
                """, (
                    profile.phone,
                    profile.customer_name,
                    json.dumps(profile.aliases),
                    profile.address,
                    profile.pincode,
                    profile.city,
                    profile.state,
                    profile.email,
                    profile.preferred_carrier,
                    profile.preferred_bank,
                    profile.payment_mode,
                    profile.order_count,
                    profile.last_order_id,
                ))
                conn.commit()
                return True

    def get_customer_profile(self, phone: Optional[str] = None, name: Optional[str] = None) -> Optional[CustomerProfile]:
        """Sub-millisecond lookup by 10-digit phone or normalized customer name/alias."""
        if not phone and not name:
            return None

        with self._get_connection() as conn:
            cursor = conn.cursor()
            row = None
            if phone:
                clean_phone = re.sub(r"\D", "", phone)[-10:]
                if len(clean_phone) == 10:
                    cursor.execute("SELECT * FROM customer_profiles WHERE phone = ?;", (clean_phone,))
                    row = cursor.fetchone()

            if not row and name:
                clean_name = name.strip()
                # 1. Exact match
                cursor.execute("SELECT * FROM customer_profiles WHERE LOWER(customer_name) = LOWER(?);", (clean_name,))
                row = cursor.fetchone()
                # 2. LIKE prefix match
                if not row and len(clean_name) >= 3:
                    cursor.execute("SELECT * FROM customer_profiles WHERE LOWER(customer_name) LIKE LOWER(?);", (f"{clean_name}%",))
                    row = cursor.fetchone()
                # 3. Check alias in JSON
                if not row and len(clean_name) >= 3:
                    cursor.execute("SELECT * FROM customer_profiles WHERE INSTR(LOWER(aliases_json), LOWER(?)) > 0;", (clean_name,))
                    row = cursor.fetchone()

            if not row:
                return None

            data = dict(row)
            aliases = json.loads(data.pop("aliases_json", "[]"))
            data.pop("created_at", None)
            data.pop("updated_at", None)
            return CustomerProfile(aliases=aliases, **data)

    def list_customer_profiles(self, limit: int = 100) -> List[CustomerProfile]:
        """Lists customer profiles ordered by order count descending."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM customer_profiles ORDER BY order_count DESC, updated_at DESC LIMIT ?;", (limit,))
            profiles = []
            for row in cursor.fetchall():
                data = dict(row)
                aliases = json.loads(data.pop("aliases_json", "[]"))
                data.pop("created_at", None)
                data.pop("updated_at", None)
                profiles.append(CustomerProfile(aliases=aliases, **data))
            return profiles

    def seed_customer_profiles_from_history(self) -> int:
        """Extracts customer profiles from existing SQLite orders and seeds customer_profiles table."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT customer_name, phone, address, pincode, email, courier_type, paid_to, payment_mode, order_id
                FROM orders
                WHERE phone GLOB '[6-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'
                  AND LENGTH(address) > 10
                ORDER BY created_at ASC;
            """)
            rows = cursor.fetchall()

        count = 0
        for r in rows:
            name = r["customer_name"].strip()
            name = re.sub(r"^(?:Order\s*|Name\s*:\s*|#order\s*\/\s*|#order\s*)", "", name, flags=re.I).strip()
            phone = r["phone"].strip()
            if not name:
                name = f"Customer_{phone[-4:]}"
            addr = r["address"].strip()
            addr = re.sub(r"^(?:Order\s*[\r\n]+)", "", addr, flags=re.I).strip()
            pin = r["pincode"]
            email = r["email"]
            courier = r["courier_type"] or "Trackon"
            bank = r["paid_to"] or "PayZapp"
            mode = r["payment_mode"] or "PREPAID"
            aliases = [name.lower()]
            first_name = name.split()[0].lower() if name.split() else ""
            if first_name and len(first_name) >= 3 and first_name not in aliases:
                aliases.append(first_name)

            prof = CustomerProfile(
                phone=phone,
                customer_name=name,
                aliases=aliases,
                address=addr,
                pincode=pin,
                email=email,
                preferred_carrier=courier,
                preferred_bank=bank,
                payment_mode=mode,
                order_count=1,
                last_order_id=r["order_id"],
            )
            self.upsert_customer_profile(prof)
            count += 1
        return count

    def seed_customer_profiles_from_zoho(self, zoho_path: Path | str) -> int:
        """Enriches customer profiles using canonical customer names and addresses from Zoho Books."""
        path = Path(zoho_path)
        if not path.exists():
            return 0

        invoices = json.loads(path.read_text(encoding="utf-8"))
        count = 0
        for inv in invoices:
            phone = inv.get("phone") or (inv.get("shipping_address") or {}).get("phone") or ""
            clean_phone = re.sub(r"\D", "", phone)[-10:]
            if len(clean_phone) != 10 or clean_phone[0] not in "6789":
                continue

            name = inv.get("customer_name", "").strip()
            name = re.sub(r"^(?:Order\s*|Name\s*:\s*|#order\s*\/\s*|#order\s*)", "", name, flags=re.I).strip()
            if not name:
                continue

            ship = inv.get("shipping_address") or {}
            bill = inv.get("billing_address") or {}
            addr = ship.get("address") or bill.get("address") or ""
            city = ship.get("city") or bill.get("city") or ""
            state = ship.get("state") or bill.get("state") or ""
            zipc = ship.get("zip") or bill.get("zip") or ""
            full_addr = f"{addr}, {city}, {state} {zipc}".strip(", ")
            email = inv.get("email")

            aliases = [name.lower()]
            first_name = name.split()[0].lower() if name.split() else ""
            if first_name and len(first_name) >= 3 and first_name not in aliases:
                aliases.append(first_name)

            prof = CustomerProfile(
                phone=clean_phone,
                customer_name=name,
                aliases=aliases,
                address=full_addr if len(full_addr) > 5 else "India",
                pincode=zipc if zipc else None,
                city=city if city else None,
                state=state if state else None,
                email=email if email else None,
                preferred_carrier="Trackon",
                preferred_bank="PayZapp",
                payment_mode="PREPAID",
                order_count=1,
                last_order_id=inv.get("invoice_number"),
            )
            self.upsert_customer_profile(prof)
            count += 1

        return count

    # =========================================================================
    # Parcel Dispatch Photos & Courier Sheet Store Primitives
    # =========================================================================

    @traced("vqlake.ssot_store.save_parcel_photo")
    def save_parcel_photo(self, photo: ParcelDispatchPhoto) -> bool:
        """Saves or updates a parcel dispatch photo under POSIX lock."""
        start_ns = time.monotonic_ns()
        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT INTO parcel_dispatch_photos (
                        photo_sha256, group_name, capture_stage, customer_name,
                        phone, pincode, courier_partner, awb_number, cod_amount_paisa,
                        matched_order_id, paired_photo_sha256, raw_ocr_text, ingested_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    ON CONFLICT(photo_sha256) DO UPDATE SET
                        group_name = excluded.group_name,
                        capture_stage = excluded.capture_stage,
                        customer_name = COALESCE(excluded.customer_name, parcel_dispatch_photos.customer_name),
                        phone = COALESCE(excluded.phone, parcel_dispatch_photos.phone),
                        pincode = COALESCE(excluded.pincode, parcel_dispatch_photos.pincode),
                        courier_partner = COALESCE(excluded.courier_partner, parcel_dispatch_photos.courier_partner),
                        awb_number = COALESCE(excluded.awb_number, parcel_dispatch_photos.awb_number),
                        cod_amount_paisa = CASE WHEN excluded.cod_amount_paisa > 0 THEN excluded.cod_amount_paisa ELSE parcel_dispatch_photos.cod_amount_paisa END,
                        matched_order_id = COALESCE(excluded.matched_order_id, parcel_dispatch_photos.matched_order_id),
                        paired_photo_sha256 = COALESCE(excluded.paired_photo_sha256, parcel_dispatch_photos.paired_photo_sha256),
                        raw_ocr_text = COALESCE(excluded.raw_ocr_text, parcel_dispatch_photos.raw_ocr_text),
                        ingested_at = excluded.ingested_at;
                """, (
                    photo.photo_sha256, photo.group_name, photo.capture_stage, photo.customer_name,
                    photo.phone, photo.pincode, photo.courier_partner, photo.awb_number,
                    photo.cod_amount_paisa, photo.matched_order_id, photo.paired_photo_sha256,
                    photo.raw_ocr_text, photo.ingested_at,
                ))
                conn.commit()
                return True

    def get_parcel_photo(self, photo_sha256: str) -> Optional[ParcelDispatchPhoto]:
        """Retrieves parcel photo by sha256."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM parcel_dispatch_photos WHERE photo_sha256 = ?;", (photo_sha256,))
            row = cursor.fetchone()
            if not row:
                return None
            return ParcelDispatchPhoto(**dict(row))

    def list_parcel_photos(self, capture_stage: Optional[str] = None) -> List[ParcelDispatchPhoto]:
        """Lists parcel dispatch photos."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if capture_stage:
                cursor.execute("SELECT * FROM parcel_dispatch_photos WHERE capture_stage = ? ORDER BY ingested_at DESC;", (capture_stage,))
            else:
                cursor.execute("SELECT * FROM parcel_dispatch_photos ORDER BY ingested_at DESC;")
            return [ParcelDispatchPhoto(**dict(r)) for r in cursor.fetchall()]

    @traced("vqlake.ssot_store.save_courier_sheet_entry")
    def save_courier_sheet_entry(self, entry: CourierSheetEntry) -> bool:
        """Saves or updates a courier sheet entry under POSIX lock."""
        start_ns = time.monotonic_ns()
        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT INTO courier_sheet_entries (
                        awb_number, dispatch_date, courier_partner, customer_name,
                        destination, cod_amount_paisa, delivery_status, source_sha256,
                        matched_order_id, ingested_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    ON CONFLICT(awb_number) DO UPDATE SET
                        dispatch_date = COALESCE(excluded.dispatch_date, courier_sheet_entries.dispatch_date),
                        courier_partner = COALESCE(excluded.courier_partner, courier_sheet_entries.courier_partner),
                        customer_name = COALESCE(excluded.customer_name, courier_sheet_entries.customer_name),
                        destination = COALESCE(excluded.destination, courier_sheet_entries.destination),
                        cod_amount_paisa = CASE WHEN excluded.cod_amount_paisa > 0 THEN excluded.cod_amount_paisa ELSE courier_sheet_entries.cod_amount_paisa END,
                        delivery_status = excluded.delivery_status,
                        source_sha256 = excluded.source_sha256,
                        matched_order_id = COALESCE(excluded.matched_order_id, courier_sheet_entries.matched_order_id),
                        ingested_at = excluded.ingested_at;
                """, (
                    entry.awb_number, entry.dispatch_date, entry.courier_partner, entry.customer_name,
                    entry.destination, entry.cod_amount_paisa, entry.delivery_status, entry.source_sha256,
                    entry.matched_order_id, entry.ingested_at,
                ))
                conn.commit()
                return True

    def get_courier_sheet_entry(self, awb_number: str) -> Optional[CourierSheetEntry]:
        """Retrieves courier sheet entry by awb_number."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM courier_sheet_entries WHERE awb_number = ?;", (awb_number,))
            row = cursor.fetchone()
            if not row:
                return None
            return CourierSheetEntry(**dict(row))

    def list_courier_sheet_entries(self) -> List[CourierSheetEntry]:
        """Lists all courier sheet entries."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM courier_sheet_entries ORDER BY ingested_at DESC;")
            return [CourierSheetEntry(**dict(r)) for r in cursor.fetchall()]

    def update_order_courier_details(
        self,
        order_id: str,
        courier_partner: str,
        awb_number: str,
        shipment_status: str = "DISPATCHED",
    ) -> bool:
        """Updates courier partner, AWB number, and shipment status on an order."""
        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    UPDATE orders SET
                        courier_partner = ?,
                        awb_number = ?,
                        shipment_status = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE order_id = ?;
                """, (courier_partner, awb_number, shipment_status, order_id))
                conn.commit()
                return cursor.rowcount > 0

    @traced("vqlake.ssot_store.upsert_vendor_profile")
    def upsert_vendor_profile(
        self,
        vendor_id: str,
        vendor_name: str,
        *,
        aliases: Optional[List[str]] = None,
        gstin: Optional[str] = None,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        payment_terms: str = "NET_15",
        default_category: str = "RAW_MATERIAL_INVENTORY",
        last_po_id: Optional[str] = None,
        increment_po_count: bool = False,
    ) -> bool:
        """Creates or updates a vendor profile under POSIX lock."""
        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT aliases_json, po_count FROM vendor_profiles WHERE vendor_id = ?;",
                    (vendor_id,),
                )
                existing = cursor.fetchone()
                merged_aliases = list(aliases or [])
                po_count = 1 if increment_po_count else 0
                if existing:
                    prev_aliases = json.loads(existing["aliases_json"] or "[]")
                    for a in prev_aliases:
                        if a not in merged_aliases:
                            merged_aliases.append(a)
                    po_count = int(existing["po_count"] or 0) + (1 if increment_po_count else 0)
                cursor.execute(
                    """
                    INSERT INTO vendor_profiles (
                        vendor_id, vendor_name, aliases_json, gstin, phone, email,
                        payment_terms, default_category, last_po_id, po_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(vendor_id) DO UPDATE SET
                        vendor_name = excluded.vendor_name,
                        aliases_json = excluded.aliases_json,
                        gstin = COALESCE(excluded.gstin, vendor_profiles.gstin),
                        phone = COALESCE(excluded.phone, vendor_profiles.phone),
                        email = COALESCE(excluded.email, vendor_profiles.email),
                        payment_terms = excluded.payment_terms,
                        default_category = excluded.default_category,
                        last_po_id = COALESCE(excluded.last_po_id, vendor_profiles.last_po_id),
                        po_count = excluded.po_count,
                        updated_at = CURRENT_TIMESTAMP;
                    """,
                    (
                        vendor_id,
                        vendor_name,
                        json.dumps(merged_aliases),
                        gstin,
                        phone,
                        email,
                        payment_terms,
                        default_category,
                        last_po_id,
                        po_count,
                    ),
                )
                conn.commit()
                return True

    def get_vendor_profile(
        self,
        vendor_id: Optional[str] = None,
        vendor_name: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Retrieves vendor profile by vendor_id or vendor_name."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if vendor_id:
                cursor.execute("SELECT * FROM vendor_profiles WHERE vendor_id = ?;", (vendor_id,))
                row = cursor.fetchone()
                if row:
                    out = dict(row)
                    out["aliases"] = json.loads(out.pop("aliases_json", "[]") or "[]")
                    return out
            if vendor_name:
                cursor.execute(
                    "SELECT * FROM vendor_profiles WHERE LOWER(vendor_name) = LOWER(?);",
                    (vendor_name.strip(),),
                )
                row = cursor.fetchone()
                if row:
                    out = dict(row)
                    out["aliases"] = json.loads(out.pop("aliases_json", "[]") or "[]")
                    return out
            return None

    @traced("vqlake.ssot_store.upsert_zoho_item_alias")
    def upsert_zoho_item_alias(
        self,
        raw_alias: str,
        zoho_item_id: str,
        canonical_name: str,
        vendor_id: Optional[str] = None,
    ) -> bool:
        """Persists a Zoho item alias mapping under POSIX lock."""
        alias_key = re.sub(r"\s+", " ", (raw_alias or "").strip().lower())
        if not alias_key or not zoho_item_id or not canonical_name:
            raise ValueError("raw_alias, zoho_item_id, and canonical_name are required")
        with self._file_lock():
            with self._get_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO zoho_item_aliases (
                        alias_key, raw_alias, zoho_item_id, canonical_name, vendor_id
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(alias_key) DO UPDATE SET
                        raw_alias = excluded.raw_alias,
                        zoho_item_id = excluded.zoho_item_id,
                        canonical_name = excluded.canonical_name,
                        vendor_id = COALESCE(excluded.vendor_id, zoho_item_aliases.vendor_id);
                    """,
                    (alias_key, raw_alias.strip(), zoho_item_id, canonical_name, vendor_id),
                )
                conn.commit()
                return True

    def get_zoho_item_alias(
        self,
        raw_alias: str,
        vendor_id: Optional[str] = None,
    ) -> Optional[Tuple[str, str]]:
        """Looks up (zoho_item_id, canonical_name) from zoho_item_aliases."""
        alias_key = re.sub(r"\s+", " ", (raw_alias or "").strip().lower())
        if not alias_key:
            return None
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if vendor_id:
                cursor.execute(
                    "SELECT zoho_item_id, canonical_name FROM zoho_item_aliases WHERE alias_key = ? AND vendor_id = ?;",
                    (alias_key, vendor_id),
                )
                row = cursor.fetchone()
                if row:
                    return (str(row["zoho_item_id"]), str(row["canonical_name"]))
            cursor.execute(
                "SELECT zoho_item_id, canonical_name FROM zoho_item_aliases WHERE alias_key = ?;",
                (alias_key,),
            )
            row = cursor.fetchone()
            if row:
                return (str(row["zoho_item_id"]), str(row["canonical_name"]))
            return None

    @traced("vqlake.ssot_store.save_purchase_order")
    def save_purchase_order(self, po_data: Dict[str, Any]) -> bool:
        """Inserts or updates a purchase order and its line items transactionally."""
        line_items = po_data.get("line_items", [])
        if not line_items:
            raise ValueError("Purchase order requires at least one line item")
        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    INSERT INTO purchase_orders (
                        po_id, vendor_id, vendor_name, zoho_po_id, zoho_po_number,
                        zoho_order_id, bill_id, bill_number, total_amount_paisa,
                        status, slack_ts, slack_channel, source, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(po_id) DO UPDATE SET
                        vendor_id = excluded.vendor_id,
                        vendor_name = excluded.vendor_name,
                        zoho_po_id = COALESCE(excluded.zoho_po_id, purchase_orders.zoho_po_id),
                        zoho_po_number = COALESCE(excluded.zoho_po_number, purchase_orders.zoho_po_number),
                        zoho_order_id = COALESCE(excluded.zoho_order_id, purchase_orders.zoho_order_id),
                        bill_id = COALESCE(excluded.bill_id, purchase_orders.bill_id),
                        bill_number = COALESCE(excluded.bill_number, purchase_orders.bill_number),
                        total_amount_paisa = excluded.total_amount_paisa,
                        status = excluded.status,
                        slack_ts = COALESCE(excluded.slack_ts, purchase_orders.slack_ts),
                        slack_channel = COALESCE(excluded.slack_channel, purchase_orders.slack_channel),
                        source = excluded.source,
                        notes = COALESCE(excluded.notes, purchase_orders.notes),
                        updated_at = CURRENT_TIMESTAMP;
                    """,
                    (
                        po_data["po_id"],
                        po_data["vendor_id"],
                        po_data["vendor_name"],
                        po_data.get("zoho_po_id"),
                        po_data.get("zoho_po_number"),
                        po_data.get("zoho_order_id"),
                        po_data.get("bill_id"),
                        po_data.get("bill_number"),
                        int(po_data["total_amount_paisa"]),
                        po_data.get("status", "DRAFT"),
                        po_data.get("slack_ts"),
                        po_data.get("slack_channel"),
                        po_data.get("source", "MANUAL"),
                        po_data.get("notes"),
                    ),
                )
                cursor.execute("DELETE FROM po_line_items WHERE po_id = ?;", (po_data["po_id"],))
                for li in line_items:
                    cursor.execute(
                        """
                        INSERT INTO po_line_items (
                            po_id, raw_name, canonical_name, zoho_item_id,
                            quantity, rate_paisa, amount_paisa, received_quantity
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            po_data["po_id"],
                            li["raw_name"],
                            li["canonical_name"],
                            li["zoho_item_id"],
                            int(li["quantity"]),
                            int(li["rate_paisa"]),
                            int(li["amount_paisa"]),
                            int(li.get("received_quantity", 0)),
                        ),
                    )
                conn.commit()
                return True

    def get_purchase_order(self, po_id: str) -> Optional[Dict[str, Any]]:
        """Fetches a purchase order and its line items by po_id."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM purchase_orders WHERE po_id = ?;", (po_id,))
            row = cursor.fetchone()
            if not row:
                return None
            out = dict(row)
            cursor.execute("SELECT * FROM po_line_items WHERE po_id = ? ORDER BY id ASC;", (po_id,))
            out["line_items"] = [dict(r) for r in cursor.fetchall()]
            return out

    def get_latest_vendor_purchase_order(
        self,
        vendor_id: Optional[str] = None,
        vendor_name: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Fetches the most recent purchase order for a vendor for auto-fill."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if vendor_id:
                cursor.execute(
                    "SELECT po_id FROM purchase_orders WHERE vendor_id = ? ORDER BY rowid DESC LIMIT 1;",
                    (vendor_id,),
                )
                row = cursor.fetchone()
                if row:
                    return self.get_purchase_order(row["po_id"])
            if vendor_name:
                cursor.execute(
                    "SELECT po_id FROM purchase_orders WHERE LOWER(vendor_name) = LOWER(?) ORDER BY rowid DESC LIMIT 1;",
                    (vendor_name.strip(),),
                )
                row = cursor.fetchone()
                if row:
                    return self.get_purchase_order(row["po_id"])
            return None

    def update_purchase_order_status(
        self,
        po_id: str,
        status: str,
        *,
        zoho_po_id: Optional[str] = None,
        zoho_po_number: Optional[str] = None,
        zoho_order_id: Optional[str] = None,
        bill_id: Optional[str] = None,
        bill_number: Optional[str] = None,
        slack_ts: Optional[str] = None,
        slack_channel: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> bool:
        """Updates purchase order status and optional references under POSIX lock."""
        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    UPDATE purchase_orders SET
                        status = ?,
                        zoho_po_id = COALESCE(?, zoho_po_id),
                        zoho_po_number = COALESCE(?, zoho_po_number),
                        zoho_order_id = COALESCE(?, zoho_order_id),
                        bill_id = COALESCE(?, bill_id),
                        bill_number = COALESCE(?, bill_number),
                        slack_ts = COALESCE(?, slack_ts),
                        slack_channel = COALESCE(?, slack_channel),
                        notes = COALESCE(?, notes),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE po_id = ?;
                    """,
                    (
                        status,
                        zoho_po_id,
                        zoho_po_number,
                        zoho_order_id,
                        bill_id,
                        bill_number,
                        slack_ts,
                        slack_channel,
                        notes,
                        po_id,
                    ),
                )
                conn.commit()
                return cursor.rowcount > 0

    def has_utr_recorded(self, utr: str) -> bool:
        """Returns True if UTR has already been used in bills_and_payments or expenses_ledger."""
        clean_utr = (utr or "").strip()
        if not clean_utr:
            return False
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM bills_and_payments WHERE utr = ? LIMIT 1;",
                (clean_utr,),
            )
            if cursor.fetchone():
                return True
            cursor.execute(
                "SELECT 1 FROM expenses_ledger WHERE utr = ? LIMIT 1;",
                (clean_utr,),
            )
            return cursor.fetchone() is not None

    @traced("vqlake.ssot_store.save_bill_payment")
    def save_bill_payment(self, bill_data: Dict[str, Any]) -> bool:
        """Inserts or updates a bill/payment record under POSIX lock."""
        with self._file_lock():
            with self._get_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO bills_and_payments (
                        bill_id, po_id, vendor_id, vendor_name, bill_number,
                        zoho_bill_id, zoho_payment_id, amount_paisa, paid_amount_paisa,
                        utr, payment_mode, ledger_category, matched_bank_tx_id,
                        status, source_image_sha256
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(bill_id) DO UPDATE SET
                        po_id = COALESCE(excluded.po_id, bills_and_payments.po_id),
                        zoho_bill_id = COALESCE(excluded.zoho_bill_id, bills_and_payments.zoho_bill_id),
                        zoho_payment_id = COALESCE(excluded.zoho_payment_id, bills_and_payments.zoho_payment_id),
                        paid_amount_paisa = excluded.paid_amount_paisa,
                        utr = COALESCE(excluded.utr, bills_and_payments.utr),
                        payment_mode = COALESCE(excluded.payment_mode, bills_and_payments.payment_mode),
                        ledger_category = excluded.ledger_category,
                        matched_bank_tx_id = COALESCE(excluded.matched_bank_tx_id, bills_and_payments.matched_bank_tx_id),
                        status = excluded.status,
                        source_image_sha256 = COALESCE(excluded.source_image_sha256, bills_and_payments.source_image_sha256),
                        updated_at = CURRENT_TIMESTAMP;
                    """,
                    (
                        bill_data["bill_id"],
                        bill_data.get("po_id"),
                        bill_data["vendor_id"],
                        bill_data["vendor_name"],
                        bill_data["bill_number"],
                        bill_data.get("zoho_bill_id"),
                        bill_data.get("zoho_payment_id"),
                        int(bill_data["amount_paisa"]),
                        int(bill_data.get("paid_amount_paisa", 0)),
                        bill_data.get("utr"),
                        bill_data.get("payment_mode"),
                        bill_data.get("ledger_category", "RAW_MATERIAL_INVENTORY"),
                        bill_data.get("matched_bank_tx_id"),
                        bill_data.get("status", "BILL_CREATED"),
                        bill_data.get("source_image_sha256"),
                    ),
                )
                conn.commit()
                return True

    def get_bill_payment(self, bill_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves a bill/payment row by bill_id."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM bills_and_payments WHERE bill_id = ?;", (bill_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_bill_payment_by_po(self, po_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves the latest bill/payment row linked to a po_id."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM bills_and_payments WHERE po_id = ? ORDER BY rowid DESC LIMIT 1;",
                (po_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    @traced("vqlake.ssot_store.claim_bank_debit_transaction")
    def claim_bank_debit_transaction(self, transaction_id: str, ref_id: str) -> bool:
        """Atomically claims an UNMATCHED DEBIT bank transaction as RECONCILED."""
        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    UPDATE bank_transactions
                    SET status = 'RECONCILED'
                    WHERE transaction_id = ?
                      AND status = 'UNMATCHED'
                      AND transaction_type = 'DEBIT';
                    """,
                    (transaction_id,),
                )
                conn.commit()
                return cursor.rowcount > 0

    @traced("vqlake.ssot_store.save_expense_entry")
    def save_expense_entry(self, expense_data: Dict[str, Any]) -> bool:
        """Saves an expense entry to expenses_ledger idempotently under POSIX lock."""
        with self._file_lock():
            with self._get_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO expenses_ledger (
                        expense_id, source, source_hash, vendor_or_merchant,
                        ledger_category, amount_paisa, utr, expense_date,
                        description, po_id, bill_id, matched_bank_tx_id, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_hash) DO UPDATE SET
                        ledger_category = excluded.ledger_category,
                        matched_bank_tx_id = COALESCE(excluded.matched_bank_tx_id, expenses_ledger.matched_bank_tx_id),
                        status = excluded.status;
                    """,
                    (
                        expense_data["expense_id"],
                        expense_data["source"],
                        expense_data["source_hash"],
                        expense_data["vendor_or_merchant"],
                        expense_data["ledger_category"],
                        int(expense_data["amount_paisa"]),
                        expense_data.get("utr"),
                        expense_data["expense_date"],
                        expense_data.get("description"),
                        expense_data.get("po_id"),
                        expense_data.get("bill_id"),
                        expense_data.get("matched_bank_tx_id"),
                        expense_data.get("status", "RECORDED"),
                    ),
                )
                conn.commit()
                return True

    def list_expenses(self, category: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Lists recorded expenses from expenses_ledger."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if category:
                cursor.execute(
                    "SELECT * FROM expenses_ledger WHERE ledger_category = ? ORDER BY rowid DESC LIMIT ?;",
                    (category, limit),
                )
            else:
                cursor.execute(
                    "SELECT * FROM expenses_ledger ORDER BY rowid DESC LIMIT ?;",
                    (limit,),
                )
            return [dict(r) for r in cursor.fetchall()]

    def enqueue_sync_outbox(
        self,
        order_id: str,
        target_system: str,
        payload_json: str,
        status: str = "PENDING",
        error_message: Optional[str] = None,
        outbox_id: Optional[str] = None,
    ) -> str:
        """Persists a 3-way sync outbox record atomically under POSIX file lock."""
        oid = outbox_id or f"obx_{uuid.uuid4().hex[:12]}"
        rec = SyncOutboxRecord(
            outbox_id=oid,
            order_id=order_id,
            target_system=target_system,
            payload_json=payload_json,
            status=status,
            error_message=error_message,
        )
        with self._file_lock():
            with self._get_connection() as conn:
                conn.execute("""
                    INSERT INTO sync_outbox (
                        outbox_id, order_id, target_system, payload_json, status, retry_count, error_message, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(outbox_id) DO UPDATE SET
                        payload_json = excluded.payload_json,
                        status = excluded.status,
                        retry_count = excluded.retry_count,
                        error_message = excluded.error_message,
                        updated_at = CURRENT_TIMESTAMP;
                """, (
                    rec.outbox_id,
                    rec.order_id,
                    rec.target_system,
                    rec.payload_json,
                    rec.status,
                    rec.retry_count,
                    rec.error_message,
                ))
                conn.commit()
        return oid

    def update_sync_outbox_status(
        self,
        outbox_id: str,
        status: str,
        error_message: Optional[str] = None,
        increment_retry: bool = False,
    ) -> bool:
        """Updates sync_outbox status and retry count."""
        with self._file_lock():
            with self._get_connection() as conn:
                cursor = conn.cursor()
                if increment_retry:
                    cursor.execute("""
                        UPDATE sync_outbox SET
                            status = ?,
                            retry_count = retry_count + 1,
                            error_message = COALESCE(?, error_message),
                            updated_at = CURRENT_TIMESTAMP
                        WHERE outbox_id = ?;
                    """, (status, error_message, outbox_id))
                else:
                    cursor.execute("""
                        UPDATE sync_outbox SET
                            status = ?,
                            error_message = COALESCE(?, error_message),
                            updated_at = CURRENT_TIMESTAMP
                        WHERE outbox_id = ?;
                    """, (status, error_message, outbox_id))
                conn.commit()
                return cursor.rowcount > 0

    def list_sync_outbox(
        self,
        order_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[SyncOutboxRecord]:
        """Lists 3-way sync outbox entries."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if order_id and status:
                cursor.execute(
                    "SELECT * FROM sync_outbox WHERE order_id = ? AND status = ? ORDER BY created_at ASC;",
                    (order_id, status),
                )
            elif order_id:
                cursor.execute(
                    "SELECT * FROM sync_outbox WHERE order_id = ? ORDER BY created_at ASC;",
                    (order_id,),
                )
            elif status:
                cursor.execute(
                    "SELECT * FROM sync_outbox WHERE status = ? ORDER BY created_at ASC;",
                    (status,),
                )
            else:
                cursor.execute("SELECT * FROM sync_outbox ORDER BY created_at ASC;")
            return [SyncOutboxRecord(**dict(r)) for r in cursor.fetchall()]

