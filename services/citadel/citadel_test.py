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


def test_citadel_slo_json_pass_exit_0_and_breach_fail_closed_exit_1(tmp_path: Path) -> None:
    from services.citadel.slo_budget import CitadelSLOBudgetEnforcer, load_slo_spec

    spec = load_slo_spec()
    assert spec.service == "citadel"
    assert len(spec.slo_targets) == 2

    db_file = tmp_path / "vqlake.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    mem_db = tmp_path / "memory.db"
    MemoryBank(mem_db)

    # 1. Compliant run (readonly_uri=True and latency <= 250ms) -> Exit 0
    snap_ok = collect_iron_triangle(
        service_dbs={"vqlake": db_file},
        memory_db_path=mem_db,
        elapsed_ms_override=Decimal("25.0"),
    )
    assert snap_ok["exit_code"] == 0
    assert snap_ok["slo_report"]["compliant"] is True
    assert snap_ok["slo_report"]["exit_code"] == 0

    # 2. Latency budget breach (> 250ms from slo.json) -> Exit 1 fail-closed
    snap_slow = collect_iron_triangle(
        service_dbs={"vqlake": db_file},
        memory_db_path=mem_db,
        elapsed_ms_override=Decimal("400.0"),
    )
    assert snap_slow["exit_code"] == 1
    assert snap_slow["slo_report"]["compliant"] is False
    assert snap_slow["slo_report"]["exit_code"] == 1
    assert "citadel_digest_latency_p95_ms" in snap_slow["slo_report"]["breached_slos"]

    # 3. Readonly URI compliance breach -> Exit 1 fail-closed
    with patch(
        "services.citadel.aggregator.probe_sqlite_readonly",
        return_value={"status": "OK", "exit_code": 0, "tables": 1, "readonly_uri": False},
    ):
        snap_rw = collect_iron_triangle(
            service_dbs={"vqlake": db_file},
            memory_db_path=mem_db,
            elapsed_ms_override=Decimal("10.0"),
        )
    assert snap_rw["exit_code"] == 1
    assert snap_rw["slo_report"]["compliant"] is False
    assert "citadel_readonly_uri_compliance" in snap_rw["slo_report"]["breached_slos"]

    # 4. Digest CLI main fails closed (Exit 1) when collected snapshot breaches slo.json
    with (
        patch("services.citadel.digest.collect_iron_triangle", return_value=snap_slow),
        patch("services.citadel.digest.send_slack_digest", return_value=True) as mock_send,
    ):
        rc_breach = main([])
        assert rc_breach == 1
        mock_send.assert_not_called()

    # 5. Digest CLI main fails closed (Exit 1) when digest runtime latency exceeds 250ms
    enforcer = CitadelSLOBudgetEnforcer(spec=spec)
    assert enforcer.record_digest_latency(Decimal("300.0")) is False
    assert enforcer.evaluate().exit_code == 1


def test_resolve_citadel_digest_channel_dynamic(tmp_path: Path, monkeypatch) -> None:
    """TDD: resolve_citadel_digest_channel resolves env, .agents/.citc slack_config.json, and fallback."""
    import json
    from services.citadel.digest import DEFAULT_DIGEST_CHANNEL, resolve_citadel_digest_channel

    monkeypatch.delenv("CITADEL_DIGEST_CHANNEL", raising=False)
    assert resolve_citadel_digest_channel(repo_root=tmp_path) == DEFAULT_DIGEST_CHANNEL

    citc_dir = tmp_path / ".citc"
    citc_dir.mkdir(parents=True, exist_ok=True)
    (citc_dir / "slack_config.json").write_text(
        json.dumps({"channels": {"citadel": "C_CITC_DIGEST"}}),
        encoding="utf-8",
    )
    assert resolve_citadel_digest_channel(repo_root=tmp_path) == "C_CITC_DIGEST"

    agents_dir = tmp_path / ".agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "slack_config.json").write_text(
        json.dumps({"channels": {"citadel": "C_AGENTS_DIGEST"}}),
        encoding="utf-8",
    )
    assert resolve_citadel_digest_channel(repo_root=tmp_path) == "C_AGENTS_DIGEST"

    monkeypatch.setenv("CITADEL_DIGEST_CHANNEL", "C_ENV_DIGEST")
    assert resolve_citadel_digest_channel(repo_root=tmp_path) == "C_ENV_DIGEST"


def test_collect_iron_triangle_tier1_slo_summary_and_negative_fail_closed(tmp_path: Path) -> None:
    """TDD + Negative: collect_iron_triangle checks Tier-1 slo.json specs and fails closed on corruption."""
    import json
    import sqlite3
    from decimal import Decimal
    from services.citadel.aggregator import collect_iron_triangle

    db_file = tmp_path / "ok.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    mem_db = tmp_path / "mem.db"

    services_root = tmp_path / "services"
    for svc in ("botmart", "citadel", "life_ops", "portfolio"):
        svc_dir = services_root / svc
        svc_dir.mkdir(parents=True, exist_ok=True)
        (svc_dir / "slo.json").write_text(
            json.dumps({"service": f"services/{svc}", "slos": [{"name": "ok", "target": "1.0"}]}),
            encoding="utf-8",
        )

    snap_ok = collect_iron_triangle(
        service_dbs={"citadel": db_file},
        memory_db_path=mem_db,
        tier1_services_root=services_root,
        elapsed_ms_override=Decimal("10.0"),
    )
    assert snap_ok["exit_code"] == 0
    summary = snap_ok["tier1_slo_summary"]
    assert summary["compliant"] is True
    assert summary["exit_code"] == 0
    assert sorted(summary["services"].keys()) == ["botmart", "citadel", "life_ops", "portfolio"]

    # Negative: corrupt slo.json in portfolio -> fail-closed exit_code 1
    (services_root / "portfolio" / "slo.json").write_text("{corrupt_json", encoding="utf-8")
    snap_bad = collect_iron_triangle(
        service_dbs={"citadel": db_file},
        memory_db_path=mem_db,
        tier1_services_root=services_root,
        elapsed_ms_override=Decimal("10.0"),
    )
    assert snap_bad["exit_code"] == 1
    assert snap_bad["tier1_slo_summary"]["compliant"] is False
    assert snap_bad["tier1_slo_summary"]["exit_code"] == 1
    assert snap_bad["tier1_slo_summary"]["services"]["portfolio"]["valid"] is False

