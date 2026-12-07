from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from pydantic import ValidationError

from base.locks import file_lock
from util.dapper import SpanRecorder, TraceContext
from .models import BuyLeadItem, LeadSignalPayload, LeadSinkRecord
from .slo_budget import SLOBudgetEnforcer

REPO_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_DB_PATH = os.path.join(REPO_DIR, "data", "indiamart_leads.db")


def calculate_latency_sec(first_seen_at: Optional[str], served_at: Optional[str]) -> Optional[int]:
    if not first_seen_at or not served_at:
        return None
    try:
        fs_str = str(first_seen_at).strip().replace("Z", "+00:00")
        s_str = str(served_at).strip().replace("Z", "+00:00")
        fs_dt = datetime.fromisoformat(fs_str)
        s_dt = datetime.fromisoformat(s_str)
        if fs_dt.tzinfo is None and s_dt.tzinfo is not None:
            fs_dt = fs_dt.replace(tzinfo=s_dt.tzinfo)
        elif fs_dt.tzinfo is not None and s_dt.tzinfo is None:
            s_dt = s_dt.replace(tzinfo=fs_dt.tzinfo)
        latency = int((s_dt - fs_dt).total_seconds())
        return max(0, latency)
    except Exception:
        return None


def get_db_connection(db_path: str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    dir_name = os.path.dirname(db_path)
    if dir_name:
        os.makedirs(dir_name, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def _write_lock(db_path: str):
    """Return file_lock for file-backed SQLite writes, or a no-op for :memory:."""
    if db_path == ":memory:":
        return contextlib.nullcontext()
    return file_lock(f"{db_path}.lock")


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS indiamart_leads (
            glid TEXT PRIMARY KEY,
            buyer_name TEXT,
            phone TEXT,
            city TEXT,
            state TEXT,
            product_name TEXT,
            query_text TEXT,
            call_attempted INTEGER,
            p_buy REAL,
            tier TEXT,
            first_seen_at TEXT,
            served_at TEXT,
            raw_payload TEXT,
            whatsapp_status TEXT DEFAULT 'PENDING',
            whatsapp_routed_at TEXT,
            is_converted INTEGER DEFAULT 0,
            converted_at TEXT,
            response_latency_sec INTEGER,
            meta_capi_synced_at TEXT,
            email TEXT,
            postal_code TEXT,
            gclid TEXT,
            fbp TEXT,
            fbc TEXT,
            rfm_tier TEXT,
            exhaustion_date TEXT,
            rto_risk_score REAL DEFAULT 0.0,
            trace_id TEXT
        );
        """
    )
    cols = {row[1] for row in conn.execute("PRAGMA table_info(indiamart_leads);").fetchall()}
    if "trace_id" not in cols:
        conn.execute("ALTER TABLE indiamart_leads ADD COLUMN trace_id TEXT;")
    conn.commit()


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    with _write_lock(db_path):
        with get_db_connection(db_path) as conn:
            _ensure_schema(conn)


class SQLiteLeadSink:
    def __init__(self, db_path: str = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        self._mem_conn: Optional[sqlite3.Connection] = None
        if self.db_path == ":memory:":
            self._mem_conn = get_db_connection(":memory:")
            _ensure_schema(self._mem_conn)
        else:
            init_db(self.db_path)

    def _connection(self):
        if self._mem_conn is not None:
            return contextlib.nullcontext(self._mem_conn)
        return get_db_connection(self.db_path)

    def insert_lead(
        self,
        lead_data: dict[str, Any] | LeadSinkRecord | BuyLeadItem | LeadSignalPayload,
        trace_context: Optional[TraceContext] = None,
        trace_id: Optional[str] = None,
        recorder: Optional[SpanRecorder] = None,
        slo_enforcer: Optional[SLOBudgetEnforcer] = None,
    ) -> bool:
        try:
            if isinstance(lead_data, LeadSinkRecord):
                record = lead_data
                raw_obj: dict[str, Any] = lead_data.model_dump(mode="json")
            elif isinstance(lead_data, (BuyLeadItem, LeadSignalPayload)):
                raw_obj = lead_data.model_dump(mode="json")
                record = LeadSinkRecord.model_validate(raw_obj)
            else:
                record = LeadSinkRecord.model_validate(lead_data)
                raw_obj = dict(lead_data)
        except ValidationError:
            if slo_enforcer is not None:
                slo_enforcer.record_schema_validation(False)
            raise

        if slo_enforcer is not None:
            slo_enforcer.record_schema_validation(True)

        explicit_tid = (
            (trace_context.trace_id if trace_context is not None else None)
            or (trace_id.strip() if isinstance(trace_id, str) and trace_id.strip() else None)
            or record.trace_id
            or (
                raw_obj.get("trace_id").strip()
                if isinstance(raw_obj.get("trace_id"), str) and raw_obj.get("trace_id").strip()
                else None
            )
        )
        effective_trace_id = explicit_tid or TraceContext.root(
            service="botmart",
            operation="lead_sink.insert_lead",
        ).trace_id

        if raw_obj.get("trace_id") != effective_trace_id:
            raw_obj["trace_id"] = effective_trace_id

        span_cm = (
            recorder.start_span(
                service="botmart",
                operation="lead_sink.insert_lead",
                parent=trace_context,
                trace_id=effective_trace_id,
                tags={"glid": record.glid},
            )
            if recorder is not None
            else contextlib.nullcontext(None)
        )

        with span_cm:
            with _write_lock(self.db_path):
                with self._connection() as conn:
                    first_seen_at = record.first_seen_at or datetime.now(timezone.utc).isoformat()
                    served_at = record.served_at
                    raw_payload = json.dumps(raw_obj, default=str)

                    latency = calculate_latency_sec(first_seen_at, served_at)

                    conn.execute(
                        """
                        INSERT OR REPLACE INTO indiamart_leads (
                            glid, buyer_name, phone, city, state, product_name, query_text,
                            call_attempted, p_buy, tier, first_seen_at, served_at, raw_payload,
                            response_latency_sec, trace_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            record.glid,
                            record.buyer_name,
                            record.phone,
                            record.city,
                            record.state,
                            record.product_name,
                            record.query_text,
                            1 if record.call_attempted else 0,
                            str(record.p_buy),
                            record.tier,
                            first_seen_at,
                            served_at,
                            raw_payload,
                            latency,
                            effective_trace_id,
                        ),
                    )
                    conn.commit()
                    return True

    def get_lead(self, glid: str) -> Optional[dict[str, Any]]:
        with self._connection() as conn:
            cursor = conn.execute(
                "SELECT * FROM indiamart_leads WHERE glid = ?;",
                (str(glid).strip(),),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return dict(row)

    def mark_served(
        self,
        glid: str,
        served_at: Optional[str] = None,
        trace_context: Optional[TraceContext] = None,
        trace_id: Optional[str] = None,
        recorder: Optional[SpanRecorder] = None,
    ) -> None:
        if served_at is None:
            served_at = datetime.now(timezone.utc).isoformat()
        clean_glid = str(glid).strip()
        with _write_lock(self.db_path):
            with self._connection() as conn:
                cursor = conn.execute(
                    "SELECT first_seen_at, response_latency_sec, trace_id FROM indiamart_leads WHERE glid = ?;",
                    (clean_glid,),
                )
                row = cursor.fetchone()
                latency_sec = None
                row_trace_id = None
                if row:
                    row_trace_id = row["trace_id"]
                    if row["first_seen_at"]:
                        latency_sec = calculate_latency_sec(row["first_seen_at"], served_at)
                    elif row["response_latency_sec"] is not None:
                        latency_sec = row["response_latency_sec"]

                resolved_tid = (
                    (trace_context.trace_id if trace_context is not None else None)
                    or (trace_id.strip() if isinstance(trace_id, str) and trace_id.strip() else None)
                    or row_trace_id
                )

                span_cm = (
                    recorder.start_span(
                        service="botmart",
                        operation="lead_sink.mark_served",
                        parent=trace_context,
                        trace_id=resolved_tid,
                        tags={"glid": clean_glid},
                    )
                    if recorder is not None
                    else contextlib.nullcontext(None)
                )

                with span_cm:
                    conn.execute(
                        """
                        UPDATE indiamart_leads
                        SET served_at = ?,
                            response_latency_sec = COALESCE(?, response_latency_sec),
                            trace_id = COALESCE(trace_id, ?)
                        WHERE glid = ?;
                        """,
                        (served_at, latency_sec, resolved_tid, clean_glid),
                    )
                    conn.commit()
