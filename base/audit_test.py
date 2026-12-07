# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Unit tests for base.audit canonical SHA-256 hash-chained logger."""

from decimal import Decimal
import json
from pathlib import Path
import pytest

from base.audit import AuditLogger, _GENESIS_HASH


def test_audit_logger_hash_chain(tmp_path: Path):
    """Valve 1: Verifies SHA-256 sequential hash chaining across multiple entries."""
    log_file = tmp_path / "test_audit.jsonl"
    logger = AuditLogger(log_file)

    # Empty log is valid
    valid, count, err = logger.verify_chain()
    assert valid is True
    assert count == 0
    assert err is None

    # Entry 1
    e1 = logger.append_entry("ORDER_CREATED", {"order_id": "ORD_001", "amount": Decimal("1500.50")})
    assert e1["seq"] == 1
    assert e1["prev_hash"] == _GENESIS_HASH
    assert len(e1["entry_hash"]) == 64

    # Entry 2
    e2 = logger.append_entry("ORDER_PAID", {"order_id": "ORD_001", "status": "SETTLED"})
    assert e2["seq"] == 2
    assert e2["prev_hash"] == e1["entry_hash"]

    # Entry 3
    e3 = logger.append_entry("ORDER_DISPATCHED", {"order_id": "ORD_001", "carrier": "BlueDart"})
    assert e3["seq"] == 3
    assert e3["prev_hash"] == e2["entry_hash"]

    # Verify chain
    valid, count, err = logger.verify_chain()
    assert valid is True
    assert count == 3
    assert err is None

    # Verify read
    entries = logger.read_entries()
    assert len(entries) == 3
    assert entries[0]["payload"]["order_id"] == "ORD_001"


def test_audit_logger_tamper_detection(tmp_path: Path):
    """Valve 2: Verifies that any disk tampering immediately breaks cryptographic validation."""
    log_file = tmp_path / "test_audit_tamper.jsonl"
    logger = AuditLogger(log_file)

    logger.append_entry("EVT_1", {"val": 100})
    logger.append_entry("EVT_2", {"val": 200})
    logger.append_entry("EVT_3", {"val": 300})

    # Tamper with line 2 payload
    lines = log_file.read_text(encoding="utf-8").splitlines()
    rec2 = json.loads(lines[1])
    rec2["payload"]["val"] = 999  # Malicious alteration
    lines[1] = json.dumps(rec2)
    log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Chain verification MUST fail
    valid, count, err = logger.verify_chain()
    assert valid is False
    assert count == 1
    assert "Hash mismatch" in str(err)
