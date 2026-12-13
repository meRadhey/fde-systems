#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic (--disable-socket) unit tests for services/vqlake/order_backfill_pipeline.py."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
from typing import Any, Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from base.slo_budget import SLOSpec, SLOTarget
from services.vqlake.models import (
    BankTransaction,
    OrderLineItemRecord,
    WhatsAppOrderRecord,
)
from services.vqlake.order_backfill_pipeline import (
    DuckDBBackfillStore,
    compute_invoice_hash,
    main as cli_main,
    resolve_pipeline_config,
    run_order_backfill_pipeline,
)
from services.vqlake.slo_budget import VQLakeSLOBudgetEnforcer
from services.vqlake.ssot_store import SSOTStore


def _write_repo_configs(
    repo_root: Path,
    *,
    write_slack: bool = True,
    write_zoho: bool = True,
) -> None:
    agents_dir = repo_root / ".agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    if write_slack:
        (agents_dir / "slack_config.json").write_text(
            json.dumps({"channel_ids": {"vqlake": "C99TESTVQLK"}}),
            encoding="utf-8",
        )
    if write_zoho:
        (agents_dir / "zoho_config.json").write_text(
            json.dumps(
                {
                    "organization_id": "60099900011",
                    "api_base": "https://www.zohoapis.in/books/v3",
                }
            ),
            encoding="utf-8",
        )


def _write_catalog(catalog_path: Path) -> None:
    catalog_path.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "item_id": "item_napro_01",
                        "name": "Naprophen — MIRACALUS",
                        "sku": "NAPRO-01",
                        "rate": 180,
                    },
                    {
                        "item_id": "item_vita_02",
                        "name": "Vita Drops",
                        "sku": "VITA-02",
                        "rate": 250,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )


def _make_order(
    order_id: str,
    *,
    timestamp_str: str,
    customer_name: str = "Aarav Sharma",
    phone: str = "9876543210",
    item_name: str = "Napro Tablet",
    qty: int = 2,
    rate_paisa: int = 18000,
    courier_paisa: int = 0,
    paid_to: str = "PayZapp",
    slack_ts: str | None = None,
) -> WhatsAppOrderRecord:
    goods_paisa = qty * rate_paisa
    total_paisa = goods_paisa + courier_paisa
    return WhatsAppOrderRecord(
        order_id=order_id,
        timestamp_str=timestamp_str,
        raw_text=f"Order {order_id} {customer_name} {item_name} x{qty}",
        normalized_text=f"Order {order_id}\n{customer_name}\n{item_name} x{qty}",
        customer_name=customer_name,
        phone=phone,
        address="Sector 14, Rohini, New Delhi",
        pincode="110085",
        goods_amount_paisa=goods_paisa,
        courier_amount_paisa=courier_paisa,
        total_amount_paisa=total_paisa,
        payment_mode="PREPAID",
        advance_amount_paisa=total_paisa,
        paid_to=paid_to,
        status="POSTED_SLACK",
        slack_ts=slack_ts,
        line_items=[
            OrderLineItemRecord(
                name=item_name,
                quantity=qty,
                rate_paisa=rate_paisa,
                amount_paisa=goods_paisa,
            )
        ],
    )


def test_clean_two_month_backfill_and_bank_match_exit_0(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ZOHO_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("SLACK_CHANNEL_ID", raising=False)
    _write_repo_configs(tmp_path)
    catalog_path = tmp_path / "zoho_catalog.json"
    _write_catalog(catalog_path)

    now_utc = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    recent_ts = (now_utc - timedelta(days=15)).isoformat()
    boundary_ts = (now_utc - timedelta(days=59)).isoformat()
    stale_ts = (now_utc - timedelta(days=75)).isoformat()

    ord_recent = _make_order(
        "ord_recent_01",
        timestamp_str=recent_ts,
        customer_name="Rohan Verma",
        phone="9811112222",
        qty=2,
        rate_paisa=18000,
        slack_ts="1796000001.000100",
    )
    ord_boundary = _make_order(
        "ord_boundary_59d",
        timestamp_str=boundary_ts,
        customer_name="Meera Nair",
        phone="9822223333",
        item_name="Vita Drops",
        qty=1,
        rate_paisa=25000,
        slack_ts="1792000002.000200",
    )
    ord_stale = _make_order(
        "ord_stale_75d",
        timestamp_str=stale_ts,
        customer_name="Old Customer",
        phone="9833334444",
        qty=1,
        rate_paisa=18000,
        slack_ts="1790000003.000300",
    )

    tx_recent = BankTransaction(
        transaction_id="TX_PZ_1001",
        bank_account="PayZapp",
        date=(now_utc - timedelta(days=14)).strftime("%Y-%m-%d"),
        amount_paisa=36000,
        transaction_type="CREDIT",
        reference_number="UPI/ord_recent_01",
        description="UPI from Rohan Verma",
    )
    tx_boundary = BankTransaction(
        transaction_id="TX_PZ_1002",
        bank_account="PayZapp",
        date=(now_utc - timedelta(days=58)).strftime("%Y-%m-%d"),
        amount_paisa=25000,
        transaction_type="CREDIT",
        reference_number="UPI/ord_boundary_59d",
        description="UPI from Meera Nair",
    )

    db_path = tmp_path / "vqlake_ssot.db"
    duckdb_path = tmp_path / "backfill.duckdb"
    held_state_path = tmp_path / "held_state.json"

    created_payloads: List[Dict[str, Any]] = []
    slack_posts: List[tuple[str, str, str]] = []

    def fake_zoho_creator(payload: Dict[str, Any]) -> Dict[str, Any]:
        created_payloads.append(payload)
        idx = len(created_payloads)
        return {
            "invoice_id": f"zinv_{idx:04d}",
            "invoice_number": f"VQ/26-27/{1000 + idx}",
            "currency_code": "INR",
        }

    def fake_slack_poster(channel: str, thread_ts: str, text: str, **_: Any) -> bool:
        slack_posts.append((channel, thread_ts, text))
        return True

    result = run_order_backfill_pipeline(
        db_path=db_path,
        duckdb_path=duckdb_path,
        orders=[ord_recent, ord_boundary, ord_stale],
        bank_transactions=[tx_recent, tx_boundary],
        days=60,
        dry_run=False,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        held_state_path=held_state_path,
        zoho_invoice_creator=fake_zoho_creator,
        slack_thread_poster=fake_slack_poster,
        notify_slack=False,
    )

    assert result.exit_code == 0
    assert result.status == "COMPLETED"
    assert result.slo_compliant is True
    assert result.orders_in_window == 2
    assert result.out_of_window_skipped_count == 1
    assert result.invoiced_count == 2
    assert result.reconciled_count == 2
    assert result.ledger_entries_count == 4
    assert result.outbox_events_count == 2
    assert len(created_payloads) == 2
    assert all(p["organization_id"] == "60099900011" for p in created_payloads)
    assert len(result.reconciliation_matches) == 2
    assert result.reconciliation_report.total_reconciled_paisa == 61000
    assert result.zoho_reconciler_discrepancies == {}
    assert len(slack_posts) == 2
    assert all(ch == "C99TESTVQLK" for ch, _, _ in slack_posts)

    # Verify DuckDB LedgerEntry double-entry balance and OutboxEvent keying
    ddb = DuckDBBackfillStore(duckdb_path)
    entries = ddb.list_ledger_entries()
    outbox = ddb.list_outbox_events()
    assert len(entries) == 4
    assert sum(e.amount_paisa for e in entries if e.entry_type == "DEBIT") == sum(
        e.amount_paisa for e in entries if e.entry_type == "CREDIT"
    )
    assert {e.aggregate_id for e in outbox} == {"ord_recent_01", "ord_boundary_59d"}
    assert all(e.status == "PUBLISHED" for e in outbox)
    expected_hash = compute_invoice_hash(ord_recent, "INR")
    assert any(expected_hash in e.event_id for e in outbox)

    # Verify CLI --days 60 --dry-run --json exits 0 cleanly
    cli_exit = cli_main(
        [
            "--days",
            "60",
            "--dry-run",
            "--json",
            "--db-path",
            str(db_path),
            "--duckdb-path",
            str(duckdb_path),
            "--catalog-path",
            str(catalog_path),
            "--repo-root",
            str(tmp_path),
            "--now-utc",
            now_utc.isoformat(),
        ]
    )
    assert cli_exit == 0


def test_duplicate_order_id_idempotency_zero_double_invoicing(tmp_path: Path) -> None:
    _write_repo_configs(tmp_path)
    catalog_path = tmp_path / "zoho_catalog.json"
    _write_catalog(catalog_path)

    now_utc = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    order = _make_order(
        "ord_dup_001",
        timestamp_str=(now_utc - timedelta(days=5)).isoformat(),
        slack_ts="1796500001.000100",
    )
    order_dup_copy = order.model_copy(deep=True)

    db_path = tmp_path / "ssot_dup.db"
    duckdb_path = tmp_path / "backfill_dup.duckdb"
    held_state_path = tmp_path / "held_dup.json"
    zoho_calls: List[str] = []

    def fake_zoho_creator(payload: Dict[str, Any]) -> Dict[str, Any]:
        zoho_calls.append(payload["order_id"])
        return {
            "invoice_id": "zinv_dup_001",
            "invoice_number": "VQ/26-27/2001",
            "currency_code": "INR",
        }

    # Run 1: same order_id appears twice in the input batch
    res1 = run_order_backfill_pipeline(
        db_path=db_path,
        duckdb_path=duckdb_path,
        orders=[order, order_dup_copy],
        days=60,
        dry_run=False,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        held_state_path=held_state_path,
        zoho_invoice_creator=fake_zoho_creator,
        slack_thread_poster=lambda *a, **k: True,
        notify_slack=False,
    )
    assert res1.exit_code == 0
    assert res1.invoiced_count == 1
    assert res1.duplicate_skipped_count == 1
    assert zoho_calls == ["ord_dup_001"]

    # Run 2: replay same order_id against persisted SSOTStore + DuckDBBackfillStore
    res2 = run_order_backfill_pipeline(
        db_path=db_path,
        duckdb_path=duckdb_path,
        orders=[order],
        days=60,
        dry_run=False,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        held_state_path=held_state_path,
        zoho_invoice_creator=fake_zoho_creator,
        slack_thread_poster=lambda *a, **k: True,
        notify_slack=False,
    )
    assert res2.exit_code == 0
    assert res2.invoiced_count == 0
    assert res2.duplicate_skipped_count == 1
    assert zoho_calls == ["ord_dup_001"]

    ddb = DuckDBBackfillStore(duckdb_path)
    assert len(ddb.list_outbox_events(aggregate_id="ord_dup_001")) == 1
    assert len(ddb.list_ledger_entries(order_id="ord_dup_001")) == 2


def test_missing_config_and_currency_mismatch_fail_closed(tmp_path: Path, monkeypatch) -> None:
    for env_var in (
        "ZOHO_ORGANIZATION_ID",
        "ZOHO_ORG_ID",
        "ZOHO_ACCESS_TOKEN",
        "ZOHO_OAUTH_TOKEN",
        "VQLAKE_SLACK_CHANNEL_ID",
        "SLACK_WATCHDOG_CHANNEL_ID",
        "SLACK_CHANNEL_ID",
        "VQLAKE_SLACK_BOT_TOKEN",
        "RANCHO_SLACK_BOT_TOKEN",
        "SLACK_BOT_TOKEN",
        "SLACK_MASTER_BOT_TOKEN",
        "META_SCUBA_SLACK_BOT_TOKEN",
    ):
        monkeypatch.delenv(env_var, raising=False)

    now_utc = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    order = _make_order("ord_cfg_01", timestamp_str=now_utc.isoformat())

    # 1. Missing Slack config -> ValueError + CLI Exit 1
    no_slack_root = tmp_path / "no_slack"
    _write_repo_configs(no_slack_root, write_slack=False, write_zoho=True)
    monkeypatch.setattr(
        "services.vqlake.order_backfill_pipeline.resolve_vqlake_slack_channel",
        lambda repo_root=None: "",
        raising=False,
    )
    with pytest.raises(ValueError, match="Slack"):
        run_order_backfill_pipeline(
            db_path=tmp_path / "ns.db",
            orders=[order],
            dry_run=True,
            now_utc=now_utc,
            repo_root=no_slack_root,
            secret_getter=lambda _: "",
        )
    assert (
        cli_main(
            [
                "--dry-run",
                "--db-path",
                str(tmp_path / "ns.db"),
                "--repo-root",
                str(no_slack_root),
            ]
        )
        == 1
    )

    # 2. Missing Zoho config -> ValueError + CLI Exit 1
    no_zoho_root = tmp_path / "no_zoho"
    _write_repo_configs(no_zoho_root, write_slack=True, write_zoho=False)
    with pytest.raises(ValueError, match="Zoho"):
        run_order_backfill_pipeline(
            db_path=tmp_path / "nz.db",
            orders=[order],
            dry_run=True,
            now_utc=now_utc,
            repo_root=no_zoho_root,
            secret_getter=lambda _: "",
        )
    assert (
        cli_main(
            [
                "--dry-run",
                "--db-path",
                str(tmp_path / "nz.db"),
                "--repo-root",
                str(no_zoho_root),
            ]
        )
        == 1
    )

    # 3. Currency mismatch (order currency USD != INR) -> ValueError
    valid_root = tmp_path / "valid"
    _write_repo_configs(valid_root)
    catalog_path = tmp_path / "cat.json"
    _write_catalog(catalog_path)

    with pytest.raises(ValueError, match="Currency mismatch"):
        run_order_backfill_pipeline(
            db_path=tmp_path / "cur1.db",
            orders=[order],
            order_currencies={"ord_cfg_01": "USD"},
            expected_currency="INR",
            dry_run=True,
            now_utc=now_utc,
            repo_root=valid_root,
            catalog_path=catalog_path,
            secret_getter=lambda _: "",
        )

    # 4. Currency mismatch returned from Zoho invoice creator -> ValueError
    with pytest.raises(ValueError, match="Currency mismatch"):
        run_order_backfill_pipeline(
            db_path=tmp_path / "cur2.db",
            orders=[order],
            expected_currency="INR",
            dry_run=False,
            now_utc=now_utc,
            repo_root=valid_root,
            catalog_path=catalog_path,
            held_state_path=tmp_path / "held_cur.json",
            zoho_invoice_creator=lambda p: {
                "invoice_id": "z_usd_1",
                "invoice_number": "VQ/USD/1",
                "currency_code": "USD",
            },
            slack_thread_poster=lambda *a, **k: True,
            notify_slack=False,
            secret_getter=lambda _: "",
        )

    # 5. Dynamic Keychain resolution works when repo config is absent
    kc_secrets = {
        "ZOHO_ORGANIZATION_ID": "60088877766",
        "ZOHO_ACCESS_TOKEN": "kc-zoho-token",
        "VQLAKE_SLACK_CHANNEL_ID": "C88KEYCHAIN",
        "VQLAKE_SLACK_BOT_TOKEN": "kc-slack-token",
    }
    cfg = resolve_pipeline_config(
        repo_root=tmp_path / "empty_repo",
        dry_run=False,
        secret_getter=lambda key: kc_secrets.get(key, ""),
    )
    assert cfg.zoho_organization_id == "60088877766"
    assert cfg.slack_channel == "C88KEYCHAIN"
    assert cfg.zoho_access_token == "kc-zoho-token"
    assert cfg.slack_bot_token == "kc-slack-token"


def test_slo_json_budget_breach_fails_closed_exit_1(tmp_path: Path) -> None:
    _write_repo_configs(tmp_path)
    catalog_path = tmp_path / "zoho_catalog.json"
    _write_catalog(catalog_path)

    now_utc = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    order = _make_order(
        "ord_slo_01",
        timestamp_str=(now_utc - timedelta(days=3)).isoformat(),
        slack_ts="1796600001.000100",
    )

    # 1. Breached VQLakeSLOBudgetEnforcer -> Exit 1 fail-closed
    bad_enforcer = VQLakeSLOBudgetEnforcer()
    bad_enforcer.record_zoho_reconciliation(False)

    res_bad = run_order_backfill_pipeline(
        db_path=tmp_path / "slo_bad.db",
        orders=[order],
        days=60,
        dry_run=True,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        slo_enforcer=bad_enforcer,
        notify_slack=False,
    )
    assert res_bad.exit_code == 1
    assert res_bad.slo_compliant is False
    assert res_bad.status == "SLO_BREACHED"
    assert res_bad.alert_receipt is not None
    assert "zoho_invoice_reconciliation_ratio" in res_bad.alert_receipt["breached_slos"]

    # 2. Runtime threshold_ms breach in custom slo.json -> Exit 1 via CLI
    custom_slo = tmp_path / "strict_runtime_slo.json"
    custom_slo.write_text(
        json.dumps(
            {
                "service": "vqlake",
                "version": "1.0.0",
                "slo_targets": [
                    {
                        "name": "backfill_runtime_budget",
                        "metric": "vqlake_backfill_runtime_ms",
                        "target_percent": 100.0,
                        "window_days": 30,
                        "threshold_ms": 0.0001,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    store = SSOTStore(db_path=tmp_path / "slo_cli.db")
    store.save_order(order)

    cli_exit = cli_main(
        [
            "--days",
            "60",
            "--dry-run",
            "--json",
            "--db-path",
            str(tmp_path / "slo_cli.db"),
            "--duckdb-path",
            str(tmp_path / "slo_cli.duckdb"),
            "--catalog-path",
            str(catalog_path),
            "--slo-path",
            str(custom_slo),
            "--repo-root",
            str(tmp_path),
            "--now-utc",
            now_utc.isoformat(),
        ]
    )
    assert cli_exit == 1

    # Sanity: SLOSpec direct runtime breach also fails closed when max_runtime_ms is 0
    res_rt = run_order_backfill_pipeline(
        db_path=tmp_path / "slo_rt.db",
        orders=[order],
        days=60,
        dry_run=True,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        max_runtime_ms=Decimal("0"),
        notify_slack=False,
    )
    assert res_rt.exit_code == 1
    assert res_rt.slo_compliant is False


def test_backfill_resolves_slack_channel_via_slo_budget_when_repo_config_missing(tmp_path: Path, monkeypatch):
    """TDD: Falls back to resolve_vqlake_slack_channel when repo slack_config.json is absent."""
    now_utc = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    catalog_path = tmp_path / "catalog.json"
    _write_catalog(catalog_path)
    monkeypatch.setattr(
        "services.vqlake.order_backfill_pipeline.resolve_vqlake_slack_channel",
        lambda repo_root=None: "#vq-orders-watchdog",
        raising=False,
    )
    res = run_order_backfill_pipeline(
        db_path=tmp_path / "fallback_ok.db",
        orders=[],
        days=60,
        dry_run=True,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        notify_slack=False,
        zoho_org_id="60012345678",
        secret_getter=lambda _k: "",
    )
    assert res.exit_code == 0


def test_backfill_fails_closed_when_both_repo_config_and_slo_resolver_empty(tmp_path: Path, monkeypatch):
    """Negative: Fails closed with ValueError when both repo config and slo_budget resolver return empty."""
    now_utc = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    catalog_path = tmp_path / "catalog.json"
    _write_catalog(catalog_path)
    monkeypatch.setattr(
        "services.vqlake.order_backfill_pipeline.resolve_vqlake_slack_channel",
        lambda repo_root=None: "",
        raising=False,
    )
    with pytest.raises(ValueError, match="Missing Slack"):
        run_order_backfill_pipeline(
            db_path=tmp_path / "fallback_fail.db",
            orders=[],
            days=60,
            dry_run=True,
            now_utc=now_utc,
            repo_root=tmp_path,
            catalog_path=catalog_path,
            notify_slack=False,
            zoho_org_id="60012345678",
            secret_getter=lambda _k: "",
        )


def test_backfill_quarantines_goods_amount_mismatch_and_processes_clean_orders(tmp_path: Path):
    """TDD: Quarantines goods_amount_paisa mismatch orders and completes clean orders (Exit 0)."""
    now_utc = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    _write_repo_configs(tmp_path, write_slack=True, write_zoho=True)
    catalog_path = tmp_path / "catalog.json"
    _write_catalog(catalog_path)

    bad_order = _make_order(
        "SLACK-1795457136.428999",
        timestamp_str=now_utc.isoformat(),
    ).model_copy(
        update={
            "goods_amount_paisa": 630000,
            "total_amount_paisa": 630000,
            "line_items": [OrderLineItemRecord(name="Item", quantity=2, rate_paisa=630000, amount_paisa=1260000)],
        }
    )
    clean_order = _make_order(
        "ord_clean_01",
        timestamp_str=now_utc.isoformat(),
    ).model_copy(
        update={
            "goods_amount_paisa": 50000,
            "total_amount_paisa": 50000,
            "line_items": [OrderLineItemRecord(name="Item", quantity=1, rate_paisa=50000, amount_paisa=50000)],
        }
    )
    res = run_order_backfill_pipeline(
        db_path=tmp_path / "quarantine.db",
        orders=[bad_order, clean_order],
        days=60,
        dry_run=True,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        notify_slack=False,
    )
    assert res.exit_code == 0
    assert res.held_count >= 1
    assert len(res.quarantined_orders) == 1
    q = res.quarantined_orders[0]
    assert q["order_id"] == "SLACK-1795457136.428999"
    assert q["reason"] == "GOODS_AMOUNT_MISMATCH"
    assert q["line_items_paisa"] == 1260000
    assert q["goods_amount_paisa"] == 630000


def test_validate_order_currency_still_raises_value_error_fail_closed():
    """Negative: Direct validate_order_currency still fails closed with ValueError on mismatch."""
    from services.vqlake.order_backfill_pipeline import validate_order_currency

    now_utc = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    bad_order = _make_order(
        "ord_bad_direct",
        timestamp_str=now_utc.isoformat(),
    ).model_copy(
        update={
            "goods_amount_paisa": 630000,
            "total_amount_paisa": 630000,
            "line_items": [OrderLineItemRecord(name="Item", quantity=2, rate_paisa=630000, amount_paisa=1260000)],
        }
    )
    with pytest.raises(ValueError, match="Goods amount mismatch"):
        validate_order_currency(bad_order)


def test_live_zoho_creator_surfaces_400_body_and_resolves_customer_id(monkeypatch):
    """TDD: _build_live_zoho_creator resolves customer_id via /contacts and surfaces 400 JSON body."""
    import io
    import urllib.error
    from services.vqlake.order_backfill_pipeline import _build_live_zoho_creator, zoho_circuit_breaker

    zoho_circuit_breaker.reset()
    calls = []

    class _FakeResp:
        def __init__(self, body_dict):
            self._raw = json.dumps(body_dict).encode("utf-8")

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=15.0):
        url = req.full_url
        method = req.get_method()
        calls.append((method, url))
        if method == "GET" and "/contacts" in url:
            return _FakeResp({"contacts": []})
        if method == "POST" and "/contacts" in url:
            return _FakeResp({"contact": {"contact_id": "cust_999"}})
        if method == "POST" and "/invoices" in url:
            body = json.loads(req.data.decode("utf-8"))
            assert body.get("customer_id") == "cust_999"
            return _FakeResp({"invoice": {"invoice_id": "inv_1", "invoice_number": "VQ/1"}})
        raise AssertionError(f"Unexpected call: {method} {url}")

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    creator = _build_live_zoho_creator(
        api_base="https://www.zohoapis.in/books/v3",
        organization_id="60080222917",
        access_token="tok_test",
    )
    res = creator({"customer_name": "Ramesh", "phone": "9999999999", "line_items": []})
    assert res["invoice_id"] == "inv_1"

    # Negative: 400 HTTPError surfaces exact Zoho JSON body
    def _fake_400(req, timeout=15.0):
        raise urllib.error.HTTPError(
            req.full_url,
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"code": 1002, "message": "Invalid GST treatment"}'),
        )

    zoho_circuit_breaker.reset()
    monkeypatch.setattr("urllib.request.urlopen", _fake_400)
    with pytest.raises(Exception, match="Invalid GST treatment"):
        creator({"customer_id": "cust_999", "line_items": []})
    zoho_circuit_breaker.reset()


def test_backfill_limit_bounds_eligible_orders(tmp_path: Path):
    """TDD: limit=1 bounds eligible_orders processed to 1."""
    now_utc = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    _write_repo_configs(tmp_path, write_slack=True, write_zoho=True)
    catalog_path = tmp_path / "catalog.json"
    _write_catalog(catalog_path)
    o1 = _make_order("ord_lim_1", timestamp_str=now_utc.isoformat())
    o2 = _make_order("ord_lim_2", timestamp_str=now_utc.isoformat())
    res = run_order_backfill_pipeline(
        db_path=tmp_path / "lim.db",
        orders=[o1, o2],
        days=60,
        dry_run=True,
        limit=1,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        notify_slack=False,
    )
    assert res.exit_code == 0
    assert res.orders_in_window == 1


def test_backfill_emits_failed_orders_on_zoho_error_and_strips_internal_keys(tmp_path: Path, monkeypatch):
    """TDD: Emits failed_orders in report on Zoho error and strips internal wrapper keys before POST /invoices."""
    import json as _json
    from services.vqlake.order_backfill_pipeline import _build_live_zoho_creator, zoho_circuit_breaker

    zoho_circuit_breaker.reset()
    sent_invoice_payloads = []

    class _FakeResp:
        def __init__(self, body_dict):
            self._raw = _json.dumps(body_dict).encode("utf-8")

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=15.0):
        url = req.full_url
        method = req.get_method()
        if method == "GET" and "/contacts" in url:
            return _FakeResp({"contacts": [{"contact_id": "cust_111"}]})
        if method == "POST" and "/invoices" in url:
            body = _json.loads(req.data.decode("utf-8"))
            sent_invoice_payloads.append(body)
            return _FakeResp({"invoice": {"invoice_id": "inv_111", "invoice_number": "VQ/111"}})
        raise AssertionError(f"Unexpected call: {method} {url}")

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    creator = _build_live_zoho_creator(
        api_base="https://www.zohoapis.in/books/v3",
        organization_id="60080222917",
        access_token="tok_test",
    )
    creator(
        {
            "endpoint": "https://www.zohoapis.in/books/v3/invoices",
            "contact_endpoint": "https://www.zohoapis.in/books/v3/contacts",
            "organization_id": "60080222917",
            "order_id": "ord_1",
            "customer_name": "Ramesh",
            "phone": "9999999999",
            "contact_payload": {"contact_name": "Ramesh"},
            "line_items": [{"item_id": "1", "quantity": 1, "rate": "100.00"}],
        }
    )
    assert len(sent_invoice_payloads) == 1
    sent = sent_invoice_payloads[0]
    assert sent["customer_id"] == "cust_111"
    for forbidden in ("endpoint", "contact_endpoint", "organization_id", "order_id", "contact_payload"):
        assert forbidden not in sent

    # Negative: failed Zoho call populates failed_orders and exits 1
    now_utc = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    _write_repo_configs(tmp_path, write_slack=True, write_zoho=True)
    catalog_path = tmp_path / "catalog.json"
    _write_catalog(catalog_path)
    o1 = _make_order("ord_fail_1", timestamp_str=now_utc.isoformat())

    def _failing_creator(_payload):
        raise RuntimeError('Zoho HTTP 400: {"code": 1002, "message": "Invalid field"}')

    res = run_order_backfill_pipeline(
        db_path=tmp_path / "fail_orders.db",
        orders=[o1],
        days=60,
        dry_run=False,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        notify_slack=False,
        zoho_invoice_creator=_failing_creator,
    )
    assert res.exit_code == 1
    assert res.failed_count == 1
    assert len(res.failed_orders) == 1
    assert res.failed_orders[0]["order_id"] == "ord_fail_1"
    assert "Invalid field" in res.failed_orders[0]["error"]


def test_ssot_list_orders_limit_none_returns_all_orders_and_dry_run(tmp_path: Path):
    now_utc = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    _write_repo_configs(tmp_path, write_slack=True, write_zoho=True)
    catalog_path = tmp_path / "catalog.json"
    _write_catalog(catalog_path)
    db_path = tmp_path / "limit_none.db"
    store = SSOTStore(db_path=db_path)

    o1 = _make_order("ord_lim_1", timestamp_str=now_utc.isoformat())
    o2 = _make_order("ord_lim_2", timestamp_str=now_utc.isoformat())
    o3 = _make_order("ord_lim_3", timestamp_str=now_utc.isoformat()).model_copy(update={"status": "POSTED_SLACK"})
    for o in (o1, o2, o3):
        store.save_order(o)

    all_orders = store.list_orders(limit=None)
    assert len(all_orders) == 3
    assert {o.order_id for o in all_orders} == {"ord_lim_1", "ord_lim_2", "ord_lim_3"}

    capped = store.list_orders(limit=2)
    assert len(capped) == 2

    res = run_order_backfill_pipeline(
        db_path=db_path,
        duckdb_path=":memory:",
        days=60,
        dry_run=True,
        limit=None,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        notify_slack=False,
    )
    assert res.exit_code == 0
    assert res.total_orders_scanned == 3
    assert res.status == "DRY_RUN_READY"


def test_backfill_skips_orders_with_existing_zoho_invoice_id_idempotently(tmp_path: Path):
    now_utc = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    _write_repo_configs(tmp_path, write_slack=True, write_zoho=True)
    catalog_path = tmp_path / "catalog.json"
    _write_catalog(catalog_path)
    db_path = tmp_path / "dedup_zoho.db"
    store = SSOTStore(db_path=db_path)

    already_inv = _make_order("ord_already_inv", timestamp_str=now_utc.isoformat())
    already_inv = already_inv.model_copy(update={"zoho_invoice_id": "zinv_existing_999"})
    fresh = _make_order("ord_fresh_1", timestamp_str=now_utc.isoformat())
    store.save_order(already_inv)
    store.save_order(fresh)

    created_ids = []

    def _creator(payload):
        created_ids.append(payload.get("order_id"))
        return {"invoice_id": "zinv_new_1", "invoice_number": "INV-NEW-1", "total": 360.0}

    res = run_order_backfill_pipeline(
        db_path=db_path,
        duckdb_path=":memory:",
        days=60,
        dry_run=False,
        limit=None,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        notify_slack=False,
        zoho_org_id="org_test",
        zoho_invoice_creator=_creator,
    )
    assert res.exit_code == 0
    assert res.duplicate_skipped_count == 1
    assert res.invoiced_count == 1
    assert created_ids == ["ord_fresh_1"]


def test_backfill_invoices_ingested_and_posted_slack_orders(tmp_path: Path):
    now_utc = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    _write_repo_configs(tmp_path, write_slack=True, write_zoho=True)
    catalog_path = tmp_path / "catalog.json"
    _write_catalog(catalog_path)
    db_path = tmp_path / "both_statuses.db"
    store = SSOTStore(db_path=db_path)

    o_ing = _make_order("ord_ing_1", timestamp_str=now_utc.isoformat())
    o_ps = _make_order("ord_ps_1", timestamp_str=now_utc.isoformat()).model_copy(update={"status": "POSTED_SLACK"})
    store.save_order(o_ing)
    store.save_order(o_ps)

    def _creator(payload):
        oid = payload.get("order_id")
        return {"invoice_id": f"zinv_{oid}", "invoice_number": f"INV-{oid}", "total": 360.0}

    res = run_order_backfill_pipeline(
        db_path=db_path,
        duckdb_path=":memory:",
        days=60,
        dry_run=False,
        limit=None,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        notify_slack=False,
        zoho_org_id="org_test",
        zoho_invoice_creator=_creator,
    )
    assert res.exit_code == 0
    assert res.invoiced_count == 2
    for oid in ("ord_ing_1", "ord_ps_1"):
        rec = store.get_order(oid)
        assert rec is not None
        assert rec.status == "INVOICE_BUILT"
        assert rec.zoho_invoice_id == f"zinv_{oid}"


def test_backfill_excludes_held_and_failed_from_zoho_recon_slo(tmp_path: Path):
    now_utc = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    _write_repo_configs(tmp_path, write_slack=True, write_zoho=True)
    catalog_path = tmp_path / "catalog.json"
    _write_catalog(catalog_path)
    db_path = tmp_path / "held_slo.db"
    store = SSOTStore(db_path=db_path)

    o_ok = _make_order("ord_ok_slo", timestamp_str=now_utc.isoformat())
    o_held = _make_order("ord_held_slo", timestamp_str=now_utc.isoformat()).model_copy(
        update={"pincode": "", "address": "No pincode address"}
    )
    store.save_order(o_ok)
    store.save_order(o_held)

    def _creator(payload):
        return {"invoice_id": "zinv_ok_slo", "invoice_number": "INV-OK-SLO", "total": 360.0}

    res = run_order_backfill_pipeline(
        db_path=db_path,
        duckdb_path=":memory:",
        days=60,
        dry_run=False,
        limit=None,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        notify_slack=False,
        zoho_org_id="org_test",
        zoho_invoice_creator=_creator,
    )
    assert res.invoiced_count == 1
    assert res.held_count == 1
    assert res.slo_compliant is True
    assert res.exit_code == 0


def test_zoho_401_auto_refresh_and_retry(tmp_path: Path, monkeypatch) -> None:
    """HTTP 401 (code 57) triggers token_refresher once, updates header, and retries to 201."""
    import io
    import json as _json
    import urllib.error
    import urllib.request
    from services.vqlake.order_backfill_pipeline import _build_live_zoho_creator

    seen_auth_headers = []
    call_count = {"invoices": 0}

    class _FakeResp:
        def __init__(self, body: dict) -> None:
            self._raw = _json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=15.0):
        seen_auth_headers.append(req.get_header("Authorization"))
        if "/contacts" in req.full_url:
            return _FakeResp({"contacts": [{"contact_id": "cust_123"}]})
        call_count["invoices"] += 1
        if call_count["invoices"] == 1:
            raise urllib.error.HTTPError(
                req.full_url,
                401,
                "Unauthorized",
                {},
                io.BytesIO(b'{"code":57,"message":"You are not authorized to perform this operation"}'),
            )
        return _FakeResp({"invoice": {"invoice_id": "zinv_401_ok", "invoice_number": "INV-401-OK"}})

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    refreshed = {"count": 0}

    def _refresher() -> str:
        refreshed["count"] += 1
        return "fresh_token_456"

    creator = _build_live_zoho_creator(
        api_base="https://www.zohoapis.in/books/v3",
        organization_id="org_123",
        access_token="stale_token_123",
        token_refresher=_refresher,
    )
    inv = creator({"customer_name": "Test Buyer", "phone": "9999999999", "line_items": []})
    assert inv["invoice_id"] == "zinv_401_ok"
    assert refreshed["count"] == 1
    assert "Zoho-oauthtoken fresh_token_456" in seen_auth_headers

    # Fail-closed when refresher itself fails
    call_count["invoices"] = 0

    def _failing_refresher() -> str:
        raise RuntimeError("refresh_failed")

    def _always_401(req, timeout=15.0):
        if "/contacts" in req.full_url:
            return _FakeResp({"contacts": [{"contact_id": "cust_123"}]})
        raise urllib.error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            {},
            io.BytesIO(b'{"code":57,"message":"You are not authorized to perform this operation"}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", _always_401)
    fail_creator = _build_live_zoho_creator(
        api_base="https://www.zohoapis.in/books/v3",
        organization_id="org_123",
        access_token="stale_token_123",
        token_refresher=_failing_refresher,
    )
    from services.vqlake.circuit_breaker import zoho_circuit_breaker
    try:
        with pytest.raises(RuntimeError, match="Zoho HTTP 401|refresh_failed"):
            fail_creator({"customer_name": "Test Buyer", "phone": "9999999999", "line_items": []})
    finally:
        zoho_circuit_breaker.reset()


def test_quarantine_test_orders_and_no_line_items(tmp_path: Path, monkeypatch) -> None:
    """TEST-* orders and SKIPPED (no_line_items) quarantine as HELD, never FAILED."""
    from services.vqlake.zoho_invoice_engine import ZohoInvoiceEngine

    now_utc = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    catalog_path = tmp_path / "zoho_catalog.json"
    _write_catalog(catalog_path)
    db_path = tmp_path / "quarantine.db"
    store = SSOTStore(db_path=db_path)

    o_test = _make_order("TEST-WA-a884c4db", timestamp_str=now_utc.isoformat())
    o_empty = _make_order("ord_no_items_1", timestamp_str=now_utc.isoformat())
    store.save_order(o_test)
    store.save_order(o_empty)

    monkeypatch.setattr(
        ZohoInvoiceEngine,
        "process_order",
        lambda self, order: {"status": "SKIPPED", "exit_code": 1, "reason": "no_line_items"},
    )

    def _creator(payload):
        raise AssertionError("Quarantined orders must not call Zoho creator")

    res = run_order_backfill_pipeline(
        db_path=db_path,
        duckdb_path=":memory:",
        days=60,
        dry_run=False,
        limit=None,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        notify_slack=False,
        zoho_org_id="org_test",
        zoho_invoice_creator=_creator,
    )
    assert res.held_count == 2
    assert res.failed_count == 0
    assert res.exit_code == 0


def test_monotonic_zoho_invoice_number_generation(tmp_path: Path) -> None:
    """Live backfill assigns monotonic VQ/26-27/NNNN invoice_number seeded from max_seq + 1."""
    now_utc = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    catalog_path = tmp_path / "zoho_catalog.json"
    _write_catalog(catalog_path)
    db_path = tmp_path / "invnum_seq.db"
    store = SSOTStore(db_path=db_path)

    existing = _make_order("ord_existing_1097", timestamp_str=now_utc.isoformat()).model_copy(
        update={
            "status": "INVOICE_BUILT",
            "zoho_invoice_id": "zinv_1097",
            "zoho_invoice_number": "VQ/26-27/1097",
        }
    )
    o1 = _make_order("ord_seq_1", timestamp_str=now_utc.isoformat())
    o2 = _make_order("ord_seq_2", timestamp_str=now_utc.isoformat())
    store.save_order(existing)
    store.save_order(o1)
    store.save_order(o2)

    seen_inv_nums = []

    def _creator(payload):
        inv_num = str(payload.get("invoice_number") or "")
        seen_inv_nums.append(inv_num)
        return {
            "invoice_id": f"zinv_{len(seen_inv_nums)}",
            "invoice_number": inv_num,
            "total": 360.0,
        }

    res = run_order_backfill_pipeline(
        db_path=db_path,
        duckdb_path=":memory:",
        days=60,
        dry_run=False,
        limit=None,
        now_utc=now_utc,
        repo_root=tmp_path,
        catalog_path=catalog_path,
        notify_slack=False,
        zoho_org_id="org_test",
        zoho_invoice_creator=_creator,
    )
    assert res.invoiced_count == 2
    assert seen_inv_nums == ["VQ/26-27/1098", "VQ/26-27/1099"]
    assert store.get_order("ord_seq_1").zoho_invoice_number == "VQ/26-27/1098"
    assert store.get_order("ord_seq_2").zoho_invoice_number == "VQ/26-27/1099"


def test_blank_invoice_number_provider_fails_closed(tmp_path: Path) -> None:
    """If invoice_number_provider returns blank/empty, ZohoInvoiceEngine fails closed before API call."""
    from services.vqlake.zoho_invoice_engine import ZohoInvoiceEngine

    now_utc = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    catalog_path = tmp_path / "zoho_catalog.json"
    _write_catalog(catalog_path)
    db_path = tmp_path / "blank_invnum.db"
    store = SSOTStore(db_path=db_path)
    order = _make_order("ord_blank_inv", timestamp_str=now_utc.isoformat())
    store.save_order(order)

    def _creator(payload):
        raise AssertionError("Creator must not be called when invoice_number is blank")

    engine = ZohoInvoiceEngine(
        store=store,
        catalog_path=catalog_path,
        zoho_invoice_creator=_creator,
        invoice_number_provider=lambda: "   ",
    )
    res = engine.process_order(order)
    assert res["status"] == "FAILED"
    assert res["exit_code"] == 1


def test_validate_invoice_currency_tax_inclusive_and_discounted() -> None:
    """Tax-inclusive Zoho line items (amount + tax_amount ~= qty * rate) pass validate_invoice_currency."""
    from services.vqlake.order_backfill_pipeline import validate_invoice_currency

    invoice = {
        "invoice_id": "4024254000001597002",
        "invoice_number": "VQ/26-27/1098",
        "currency_code": "INR",
        "is_inclusive_tax": True,
        "total": "1350.00",
        "line_items": [
            {
                "name": "Product A",
                "quantity": 2,
                "rate": "675.00",
                "amount": "1144.07",
                "tax_amount": "205.93",
                "discount_amount": "0.00",
            }
        ],
    }
    validate_invoice_currency(invoice, expected_currency="INR")


def test_validate_invoice_currency_true_math_corruption_fails_closed() -> None:
    """True arithmetic corruption (qty * rate != amount and != amount + tax_amount) still raises ValueError."""
    from services.vqlake.order_backfill_pipeline import validate_invoice_currency

    corrupted = {
        "invoice_id": "zinv_corrupt_1",
        "invoice_number": "VQ/26-27/9999",
        "currency_code": "INR",
        "is_inclusive_tax": True,
        "total": "800.00",
        "line_items": [
            {
                "name": "Product A",
                "quantity": 2,
                "rate": "500.00",
                "amount": "800.00",
                "tax_amount": "0.00",
                "discount_amount": "0.00",
            }
        ],
    }
    with pytest.raises(ValueError, match="Line item math mismatch"):
        validate_invoice_currency(corrupted, expected_currency="INR")


def test_validate_invoice_currency_gst_rounding_tolerance_passes() -> None:
    """0.01/0.02 GST-inclusive split rounding delta passes validate_invoice_currency."""
    from services.vqlake.order_backfill_pipeline import validate_invoice_currency

    invoice = {
        "invoice_id": "4024254000001598002",
        "invoice_number": "VQ/26-27/1099",
        "currency_code": "INR",
        "is_inclusive_tax": True,
        "total": "1500.00",
        "line_items": [
            {
                "name": "Naprophen 250mg",
                "quantity": 5,
                "rate": "300.00",
                "amount": "1271.19",
                "tax_amount": "228.82",
                "discount_amount": "0.00",
            }
        ],
    }
    validate_invoice_currency(invoice, expected_currency="INR")


def test_validate_invoice_currency_exceeds_rounding_tolerance_fails_closed() -> None:
    """Delta >= 0.03 fails closed with ValueError('Line item math mismatch...')."""
    from services.vqlake.order_backfill_pipeline import validate_invoice_currency

    bad = {
        "invoice_id": "zinv_bad_rounding",
        "invoice_number": "VQ/26-27/9998",
        "currency_code": "INR",
        "is_inclusive_tax": True,
        "total": "1500.03",
        "line_items": [
            {
                "name": "Naprophen 250mg",
                "quantity": 5,
                "rate": "300.00",
                "amount": "1271.21",
                "tax_amount": "228.82",
                "discount_amount": "0.00",
            }
        ],
    }
    with pytest.raises(ValueError, match="Line item math mismatch"):
        validate_invoice_currency(bad, expected_currency="INR")
