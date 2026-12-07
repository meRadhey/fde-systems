# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""base/audit.py - Canonical SHA-256 Hash-Chained Audit Logging Primitive.

Enforces:
1. Microsecond ISO-8601 UTC timestamping.
2. POSIX atomic file locking (fcntl.flock).
3. Cryptographic SHA-256 hash chaining (prev_hash -> entry_hash) for non-repudiation.
4. Deterministic canonical JSON serialization (sorted keys, Decimal and datetime conversion).
5. Fast bidirectional integrity verification (verify_chain).
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import fcntl
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

_GENESIS_HASH = "0" * 64


def _canonical_json_default(obj: Any) -> Any:
    """Canonical JSON encoder for Decimal, datetime, date, and Path types."""
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def compute_entry_hash(
    seq: int,
    timestamp: str,
    event_type: str,
    payload: Dict[str, Any],
    prev_hash: str,
) -> str:
    """Computes deterministic SHA-256 digest of an audit entry."""
    canonical = json.dumps(
        {
            "seq": seq,
            "timestamp": timestamp,
            "event_type": event_type,
            "payload": payload,
            "prev_hash": prev_hash,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=_canonical_json_default,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AuditLogger:
    """Universal canonical SHA-256 hash-chained JSONL audit logger."""

    def __init__(self, log_path: Union[str, Path]):
        self.log_path = Path(log_path).resolve()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def append_entry(
        self,
        event_type: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Atomically appends a hash-chained record under POSIX flock."""
        with open(self.log_path, "a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                handle.seek(0)
                content = handle.read()
                lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
                seq = 1
                prev_hash = _GENESIS_HASH
                if lines:
                    last_entry = json.loads(lines[-1])
                    seq = int(last_entry["seq"]) + 1
                    prev_hash = str(last_entry["entry_hash"])

                ts = datetime.now(timezone.utc).isoformat()
                entry_hash = compute_entry_hash(seq, ts, event_type, payload, prev_hash)
                record = {
                    "seq": seq,
                    "timestamp": ts,
                    "event_type": event_type,
                    "payload": payload,
                    "prev_hash": prev_hash,
                    "entry_hash": entry_hash,
                }
                handle.seek(0, os.SEEK_END)
                handle.write(
                    json.dumps(record, sort_keys=True, default=_canonical_json_default) + "\n"
                )
                handle.flush()
                os.fsync(handle.fileno())
                return record
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def verify_chain(self) -> Tuple[bool, int, Optional[str]]:
        """Verifies full cryptographic hash-chain integrity.

        Returns (is_valid, total_entries, error_message).
        """
        if not self.log_path.is_file():
            return True, 0, None

        with open(self.log_path, "r", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
            try:
                lines = [ln.strip() for ln in handle if ln.strip()]
                expected_prev = _GENESIS_HASH
                for idx, line in enumerate(lines, 1):
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError as exc:
                        return False, idx - 1, f"Line {idx}: JSON decode error ({exc})"

                    if record.get("seq") != idx:
                        return False, idx - 1, f"Line {idx}: Sequence mismatch (expected {idx}, got {record.get('seq')})"

                    if record.get("prev_hash") != expected_prev:
                        return False, idx - 1, f"Line {idx}: Broken hash chain (expected {expected_prev}, got {record.get('prev_hash')})"

                    recomputed = compute_entry_hash(
                        record["seq"],
                        record["timestamp"],
                        record["event_type"],
                        record["payload"],
                        expected_prev,
                    )
                    if record.get("entry_hash") != recomputed:
                        return False, idx - 1, f"Line {idx}: Hash mismatch (tampered entry)"

                    expected_prev = record["entry_hash"]

                return True, len(lines), None
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def read_entries(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """Reads recorded entries in chronological order."""
        if not self.log_path.is_file():
            return []
        with open(self.log_path, "r", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
            try:
                records = [json.loads(ln.strip()) for ln in handle if ln.strip()]
                if limit is not None and limit > 0:
                    return records[-limit:]
                return records
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
