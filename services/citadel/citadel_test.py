"""Hermetic tests for //services/citadel."""

import sqlite3
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from base.memory_bank import MemoryBank
from services.citadel.aggregator import collect_iron_triangle, probe_sqlite_readonly
from services.citadel.digest import format_digest_text, send_slack_digest


def test_citadel_parity_files_exist() -> None:
    root = Path(__file__).resolve().parent
    required = [
        "BUILD.bazel",
        "OWNERS",
        "AGENTS.md",
        "GEMINI.md",
        "CONTEXT.md",
        "slo.json",
        "citadel_test.py",
        "aggregator.py",
        "digest.py",
    ]
    for name in required:
        assert (root / name).is_file(), f"Missing parity file: {name}"


def test_probe_missing_db_returns_no_data_exit_1(tmp_path: Path) -> None:
    res = probe_sqlite_readonly(tmp_path / "missing.db")
    assert res["status"] == "NO_DATA"
    assert res["exit_code"] == 1


def test_collect_iron_triangle_happy_path(tmp_path: Path) -> None:
    db_file = tmp_path / "vqlake.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    mem_db = tmp_path / "memory.db"
    bank = MemoryBank(mem_db)
    bank.upsert_memory(
        scope="semantic",
        service="services/citadel",
        content="Citadel enforces zero float paisa.",
        source_trust="TRUSTED_OWNER",
    )

    snap = collect_iron_triangle(
        service_dbs={"vqlake": db_file},
        memory_db_path=mem_db,
        cost_usd=Decimal("0.001000"),
    )
    assert snap["exit_code"] == 0
    assert snap["failed_services"] == []
    assert snap["memory_hits"] == 1
    assert snap["cost_usd_str"] == "0.001000"


def test_send_slack_digest_routes_through_slack_master(tmp_path: Path) -> None:
    snap = {
        "timestamp_utc": "2026-12-11T16:00:00+00:00",
        "day": "Friday",
        "failed_services": [],
        "memory_hits": 2,
        "cost_usd_str": "0.000500",
        "exit_code": 0,
    }
    assert "GREEN (Exit 0)" in format_digest_text(snap)
    with patch("services.citadel.digest._default_http_post", return_value={"ok": True}) as mock_post:
        ok = send_slack_digest("C_TEST", snap, token="DUMMY_TEST_TOKEN")
        assert ok is True
        mock_post.assert_called_once()
