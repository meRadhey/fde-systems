"""base.memory_bank: Deterministic SQLite WAL + FTS5 persistent memory for Chief of Staff."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from base.locks import file_lock

DEFAULT_MEMORY_DB_PATH = Path(os.path.expanduser("~/.fde/memory_bank.db"))

_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS memories (
    memory_id       TEXT PRIMARY KEY,
    dedup_key       TEXT NOT NULL UNIQUE,
    scope           TEXT NOT NULL CHECK (scope IN ('semantic', 'episodic')),
    service         TEXT NOT NULL,
    content         TEXT NOT NULL CHECK (length(content) > 0 AND length(content) <= 4096),
    source_trust    TEXT NOT NULL CHECK (source_trust IN ('TRUSTED_OWNER', 'SYSTEM_VERIFIED', 'UNTRUSTED_INGRESS')),
    is_quarantined  INTEGER NOT NULL DEFAULT 0 CHECK (is_quarantined IN (0, 1)),
    ttl_utc         TEXT,
    created_at_utc  TEXT NOT NULL,
    updated_at_utc  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memories_service_scope
    ON memories(service, scope, is_quarantined);
CREATE INDEX IF NOT EXISTS idx_memories_ttl
    ON memories(ttl_utc) WHERE ttl_utc IS NOT NULL;

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    memory_id UNINDEXED,
    service,
    content,
    content='memories',
    content_rowid='rowid'
);

CREATE TABLE IF NOT EXISTS memory_audit_log (
    audit_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id       TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE RESTRICT,
    action          TEXT NOT NULL CHECK (action IN ('INSERT', 'DEDUP_MERGE', 'QUARANTINE', 'EXPIRE')),
    actor_cl        TEXT NOT NULL,
    cost_usd_str    TEXT NOT NULL DEFAULT '0.000000',
    exit_code       INTEGER NOT NULL CHECK (exit_code IN (0, 1)),
    logged_at_utc   TEXT NOT NULL
);
"""


def compute_dedup_key(scope: str, service: str, content: str) -> str:
    """Computes deterministic SHA-256 deduplication key."""
    normalized = " ".join(content.strip().split()).lower()
    raw = f"{scope.strip().lower()}:{service.strip().lower()}:{normalized}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class MemoryBank:
    """Thread- and process-safe SQLite WAL + FTS5 persistent memory store."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path or DEFAULT_MEMORY_DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.db_path.with_suffix(".lock")
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_db(self) -> None:
        with file_lock(str(self.lock_path), blocking=True):
            with self._connect() as conn:
                conn.executescript(_SCHEMA_SQL)

    def upsert_memory(
        self,
        *,
        scope: Literal["semantic", "episodic"],
        service: str,
        content: str,
        source_trust: Literal["TRUSTED_OWNER", "SYSTEM_VERIFIED", "UNTRUSTED_INGRESS"],
        actor_cl: str = "CL_UNKNOWN",
        ttl_utc: Optional[str] = None,
        cost_usd: Decimal = Decimal("0.000000"),
    ) -> Dict[str, Any]:
        """Inserts or deduplicates a memory entry; quarantines UNTRUSTED_INGRESS."""
        clean_content = content.strip()
        if not clean_content or len(clean_content) > 4096:
            raise ValueError("content must be between 1 and 4096 characters")

        dedup_key = compute_dedup_key(scope, service, clean_content)
        now_utc = datetime.now(timezone.utc).isoformat()
        is_quarantined = 1 if source_trust == "UNTRUSTED_INGRESS" else 0
        cost_str = f"{Decimal(cost_usd):.6f}"

        with file_lock(str(self.lock_path), blocking=True):
            with self._connect() as conn:
                existing = conn.execute(
                    "SELECT memory_id, is_quarantined FROM memories WHERE dedup_key = ?",
                    (dedup_key,),
                ).fetchone()

                if existing:
                    memory_id = str(existing["memory_id"])
                    conn.execute(
                        "UPDATE memories SET updated_at_utc = ?, ttl_utc = COALESCE(?, ttl_utc) WHERE memory_id = ?",
                        (now_utc, ttl_utc, memory_id),
                    )
                    action = "DEDUP_MERGE"
                else:
                    memory_id = f"mem_{uuid.uuid4().hex[:12]}"
                    conn.execute(
                        """
                        INSERT INTO memories (
                            memory_id, dedup_key, scope, service, content,
                            source_trust, is_quarantined, ttl_utc, created_at_utc, updated_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            memory_id,
                            dedup_key,
                            scope,
                            service,
                            clean_content,
                            source_trust,
                            is_quarantined,
                            ttl_utc,
                            now_utc,
                            now_utc,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO memories_fts(memory_id, service, content) VALUES (?, ?, ?)",
                        (memory_id, service, clean_content),
                    )
                    action = "QUARANTINE" if is_quarantined else "INSERT"

                conn.execute(
                    """
                    INSERT INTO memory_audit_log (
                        memory_id, action, actor_cl, cost_usd_str, exit_code, logged_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (memory_id, action, actor_cl, cost_str, 0, now_utc),
                )
                return {
                    "memory_id": memory_id,
                    "dedup_key": dedup_key,
                    "action": action,
                    "is_quarantined": is_quarantined,
                    "exit_code": 0,
                }

    def search_memories(
        self,
        query: str,
        *,
        service: Optional[str] = None,
        include_quarantined: bool = False,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """Searches memories via FTS5, excluding quarantined entries by default."""
        clean_q = query.strip()
        if not clean_q:
            return []

        sql = """
            SELECT m.memory_id, m.scope, m.service, m.content, m.source_trust,
                   m.is_quarantined, m.updated_at_utc
            FROM memories_fts f
            JOIN memories m ON m.memory_id = f.memory_id
            WHERE memories_fts MATCH ?
        """
        params: List[Any] = [clean_q]
        if not include_quarantined:
            sql += " AND m.is_quarantined = 0"
        if service:
            sql += " AND m.service = ?"
            params.append(service)
        sql += " ORDER BY m.updated_at_utc DESC LIMIT ?"
        params.append(limit)

        with self._connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [dict(r) for r in rows]
