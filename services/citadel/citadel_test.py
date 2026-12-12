"""Hermetic tests for //services/citadel."""

import sqlite3
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from base.memory_bank import MemoryBank
from services.citadel.aggregator import collect_iron_triangle, probe_sqlite_readonly
from services.citadel.digest import (
    DEFAULT_DIGEST_CHANNEL,
    format_digest_text,
    main,
    send_slack_digest,
)


def test_citadel_parity_files_exist() -> None:
    root = Path(__file__).resolve().parent
    required = [
        "BUILD.bazel",
        "OWNERS",
        "AGENTS.md",
        "GEMINI.md",
        "CONTEXT.md",
        "slo.json",
        "README.md",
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
    expected_text = format_digest_text(snap)
    assert "GREEN (Exit 0)" in expected_text
    with patch("services.citadel.digest._default_http_post", return_value={"ok": True}) as mock_post:
        ok = send_slack_digest("C_TEST", snap, token="DUMMY_TEST_TOKEN")
        assert ok is True
        mock_post.assert_called_once_with(
            "https://slack.com/api/chat.postMessage",
            {
                "channel": "C_TEST",
                "text": expected_text,
            },
            {
                "Authorization": "Bearer DUMMY_TEST_TOKEN",
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        url_arg, payload_arg, headers_arg = mock_post.call_args.args
        assert isinstance(url_arg, str)
        assert isinstance(payload_arg, dict)
        assert isinstance(headers_arg, dict)


def test_digest_main_collects_and_sends_hermetic(monkeypatch) -> None:
    monkeypatch.delenv("CITADEL_DIGEST_CHANNEL", raising=False)
    fake_snap = {
        "timestamp_utc": "2026-12-11T16:00:00+00:00",
        "day": "Friday",
        "failed_services": [],
        "memory_hits": 1,
        "cost_usd_str": "0.000000",
        "exit_code": 0,
    }
    with (
        patch("services.citadel.digest.collect_iron_triangle", return_value=fake_snap) as mock_collect,
        patch("services.citadel.digest.send_slack_digest", return_value=True) as mock_send,
    ):
        rc = main([])
        assert rc == 0
        mock_collect.assert_called_once_with()
        mock_send.assert_called_once_with(DEFAULT_DIGEST_CHANNEL, fake_snap)


def test_digest_main_respects_env_and_fails_closed(monkeypatch) -> None:
    monkeypatch.setenv("CITADEL_DIGEST_CHANNEL", "C_ENV_DIGEST")
    fake_snap = {
        "timestamp_utc": "2026-12-11T16:00:00+00:00",
        "day": "Friday",
        "failed_services": ["vqlake"],
        "memory_hits": 0,
        "cost_usd_str": "0.000000",
        "exit_code": 1,
    }
    with (
        patch("services.citadel.digest.collect_iron_triangle", return_value=fake_snap),
        patch("services.citadel.digest.send_slack_digest", return_value=False) as mock_send,
    ):
        rc = main([])
        assert rc == 1
        mock_send.assert_called_once_with("C_ENV_DIGEST", fake_snap)
