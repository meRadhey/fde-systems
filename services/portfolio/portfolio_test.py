# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic Unit Test Suite for IndMoney Portfolio & Valuation Engine."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import pytest
from pydantic import ValidationError

from services.portfolio.cio_market_pillars import (
    CIOMarketAssessment,
    InternalBookSyncPillar,
    MarketRegime,
    StressLevel,
)
from services.portfolio.cio_valves import (
    CorporateActionType,
    HoldingPeriodStatus,
    SettlementState,
    TaxLot,
)

from services.portfolio.models import (
    AssetAllocation,
    AssetClass,
    HoldingItem,
    PortfolioSnapshot,
    quantize_money,
)
from services.portfolio.sync_engine import IndMoneySyncEngine
from services.portfolio.valuation_engine import (
    build_portfolio_snapshot,
    compute_allocations,
    compute_asset_breakdown,
    evaluate_portfolio_metrics,
    revalue_portfolio,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def test_golden_portfolio_fixture():
    fixture_path = FIXTURES_DIR / "golden_portfolio.json"
    assert fixture_path.exists(), f"Golden fixture missing at {fixture_path}"

    with open(fixture_path, encoding="utf-8") as f:
        data = json.load(f)

    snapshot = PortfolioSnapshot(**data)
    assert snapshot.snapshot_id == "SNAP-IND-20261123-001"
    assert snapshot.account_id == "IND-USER-984210"
    assert snapshot.total_networth == Decimal("1845000.00")
    assert snapshot.total_invested == Decimal("1520000.00")
    assert snapshot.total_unrealized_pnl == Decimal("325000.00")
    assert len(snapshot.holdings) == 5
    assert len(snapshot.allocations) == 3


def test_holding_item_math_precision():
    item = HoldingItem(
        holding_id="HOLD-TCS-001",
        symbol="TCS",
        name="Tata Consultancy Services Ltd",
        asset_class=AssetClass.IND_STOCK,
        units=Decimal("50.000"),
        avg_price=Decimal("3500.00"),
        current_price=Decimal("4100.00"),
        invested_value=Decimal("175000.00"),
        current_value=Decimal("205000.00"),
        unrealized_pnl=Decimal("30000.00"),
        unrealized_pnl_pct=Decimal("17.14"),
    )
    assert item.invested_value == Decimal("175000.00")
    assert item.current_value == Decimal("205000.00")
    assert item.unrealized_pnl == Decimal("30000.00")


def test_negative_holding_math_tampering_rejected():
    # 1. Invested value mismatch
    with pytest.raises(ValidationError, match="Holding math mismatch on invested_value"):
        HoldingItem(
            holding_id="TAMPER-001",
            symbol="INFY",
            name="Infosys Ltd",
            asset_class=AssetClass.IND_STOCK,
            units=Decimal("10.000"),
            avg_price=Decimal("1500.00"),
            current_price=Decimal("1600.00"),
            invested_value=Decimal("99999.00"),  # Tampered: should be 15000.00
            current_value=Decimal("16000.00"),
            unrealized_pnl=Decimal("1000.00"),
            unrealized_pnl_pct=Decimal("6.67"),
        )

    # 2. Current value mismatch
    with pytest.raises(ValidationError, match="Holding math mismatch on current_value"):
        HoldingItem(
            holding_id="TAMPER-002",
            symbol="INFY",
            name="Infosys Ltd",
            asset_class=AssetClass.IND_STOCK,
            units=Decimal("10.000"),
            avg_price=Decimal("1500.00"),
            current_price=Decimal("1600.00"),
            invested_value=Decimal("15000.00"),
            current_value=Decimal("88888.00"),  # Tampered: should be 16000.00
            unrealized_pnl=Decimal("1000.00"),
            unrealized_pnl_pct=Decimal("6.67"),
        )

    # 3. Unrealized PnL mismatch
    with pytest.raises(ValidationError, match="Holding math mismatch on unrealized_pnl"):
        HoldingItem(
            holding_id="TAMPER-003",
            symbol="INFY",
            name="Infosys Ltd",
            asset_class=AssetClass.IND_STOCK,
            units=Decimal("10.000"),
            avg_price=Decimal("1500.00"),
            current_price=Decimal("1600.00"),
            invested_value=Decimal("15000.00"),
            current_value=Decimal("16000.00"),
            unrealized_pnl=Decimal("5555.00"),  # Tampered: should be 1000.00
            unrealized_pnl_pct=Decimal("6.67"),
        )

    # 4. Negative units rejected
    with pytest.raises(ValidationError):
        HoldingItem(
            holding_id="TAMPER-004",
            symbol="INFY",
            name="Infosys Ltd",
            asset_class=AssetClass.IND_STOCK,
            units=Decimal("-5.000"),  # Negative units
            avg_price=Decimal("1500.00"),
            current_price=Decimal("1600.00"),
            invested_value=Decimal("7500.00"),
            current_value=Decimal("8000.00"),
            unrealized_pnl=Decimal("500.00"),
            unrealized_pnl_pct=Decimal("6.67"),
        )


def test_negative_snapshot_math_tampering_rejected():
    item = HoldingItem(
        holding_id="HOLD-TCS-001",
        symbol="TCS",
        name="Tata Consultancy Services Ltd",
        asset_class=AssetClass.IND_STOCK,
        units=Decimal("10.000"),
        avg_price=Decimal("3500.00"),
        current_price=Decimal("4000.00"),
        invested_value=Decimal("35000.00"),
        current_value=Decimal("40000.00"),
        unrealized_pnl=Decimal("5000.00"),
        unrealized_pnl_pct=Decimal("14.29"),
    )
    alloc = AssetAllocation(
        asset_class=AssetClass.IND_STOCK,
        total_current_value=Decimal("40000.00"),
        total_invested_value=Decimal("35000.00"),
        total_unrealized_pnl=Decimal("5000.00"),
        percentage_of_networth=Decimal("100.00"),
        holding_count=1,
    )

    # 1. Tampered total_assets_value
    with pytest.raises(ValidationError, match="Portfolio total_assets_value mismatch"):
        PortfolioSnapshot(
            snapshot_id="SNAP-TAMPER-1",
            account_id="ACC-001",
            total_assets_value=Decimal("99999.00"),  # Tampered: should be 40000.00
            total_liabilities_value=Decimal("0.00"),
            total_networth=Decimal("99999.00"),
            total_invested=Decimal("35000.00"),
            total_unrealized_pnl=Decimal("5000.00"),
            total_unrealized_pnl_pct=Decimal("14.29"),
            holdings=[item],
            allocations=[alloc],
        )

    # 2. Tampered total_networth
    with pytest.raises(ValidationError, match="Portfolio networth mismatch"):
        PortfolioSnapshot(
            snapshot_id="SNAP-TAMPER-2",
            account_id="ACC-001",
            total_assets_value=Decimal("40000.00"),
            total_liabilities_value=Decimal("0.00"),
            total_networth=Decimal("12345.00"),  # Tampered: should be 40000.00
            total_invested=Decimal("35000.00"),
            total_unrealized_pnl=Decimal("5000.00"),
            total_unrealized_pnl_pct=Decimal("14.29"),
            holdings=[item],
            allocations=[alloc],
        )


def test_revalue_portfolio_flow():
    holdings = [
        HoldingItem(
            holding_id="HOLD-1",
            symbol="RELIANCE",
            name="Reliance Industries Ltd",
            asset_class=AssetClass.IND_STOCK,
            units=Decimal("10.000"),
            avg_price=Decimal("2000.00"),
            current_price=Decimal("2500.00"),
            invested_value=Decimal("20000.00"),
            current_value=Decimal("25000.00"),
            unrealized_pnl=Decimal("5000.00"),
            unrealized_pnl_pct=Decimal("25.00"),
        )
    ]
    price_feed = {"RELIANCE": Decimal("3000.00")}
    updated = revalue_portfolio(holdings, price_feed)
    assert len(updated) == 1
    assert updated[0].current_price == Decimal("3000.00")
    assert updated[0].current_value == Decimal("30000.00")
    assert updated[0].unrealized_pnl == Decimal("10000.00")
    assert updated[0].day_change == Decimal("5000.00")

    # Negative price rejected
    with pytest.raises(ValueError, match="Negative price received"):
        revalue_portfolio(holdings, {"RELIANCE": Decimal("-100.00")})


def test_evaluate_portfolio_metrics():
    fixture_path = FIXTURES_DIR / "golden_portfolio.json"
    with open(fixture_path, encoding="utf-8") as f:
        data = json.load(f)
    snapshot = PortfolioSnapshot(**data)
    metrics = evaluate_portfolio_metrics(snapshot)

    assert metrics.account_id == "IND-USER-984210"
    assert metrics.top_performer == "PPFAS-FLEXI"
    assert metrics.worst_performer == "EPF-CORPUS"
    assert metrics.largest_holding == "PPFAS-FLEXI"
    assert metrics.equity_debt_ratio == "82:18"


def test_sync_engine_persistence(tmp_path):
    engine = IndMoneySyncEngine(storage_dir=tmp_path)
    raw_holdings = [
        {
            "symbol": "TCS",
            "name": "Tata Consultancy Services Ltd",
            "asset_type": "IND_STOCK",
            "units": 10,
            "avg_price": 3000.0,
            "current_price": 3500.0,
        },
        {
            "symbol": "HDFCBANK",
            "name": "HDFC Bank Ltd",
            "asset_type": "IND_STOCK",
            "units": 20,
            "avg_price": 1400.0,
            "current_price": 1600.0,
        },
    ]

    snapshot = engine.sync_from_payload(
        account_id="USER-TEST-123",
        raw_holdings=raw_holdings,
        snapshot_id="SNAP-TEST-001",
    )
    assert snapshot.total_invested == Decimal("58000.00")
    assert snapshot.total_assets_value == Decimal("67000.00")
    assert snapshot.total_unrealized_pnl == Decimal("9000.00")

    # Verify reloading from disk
    loaded = engine.load_latest_snapshot("USER-TEST-123")
    assert loaded is not None
    assert loaded.snapshot_id == "SNAP-TEST-001"
    assert loaded.total_networth == Decimal("67000.00")


def test_slack_watchdog_pulse_blocks():
    from services.portfolio.slack_watchdog import build_portfolio_pulse_blocks

    mock_snapshot = {
        "summary": {
            "indmoney_total_networth": 5591639.99,
            "kite_direct_equity_valuation": 530087.05,
            "groww_direct_equity_valuation": 61841.10,
            "groww_mutual_funds_valuation": 3314946.00,
            "us_stocks_valuation": 793683.71,
            "us_wallet_cash": 484159.88,
            "gold_valuation": 125070.00,
        }
    }
    mock_groww = {
        "groww_stocks_total": 61841.10,
        "groww_mf_total": 3314946.00,
    }

    blocks = build_portfolio_pulse_blocks(mock_snapshot, mock_groww)
    assert len(blocks) >= 5
    assert blocks[0]["type"] == "header"
    assert "Portfolio Engine WatchDog" in blocks[0]["text"]["text"]
    assert blocks[1]["type"] == "context"
    assert "Day & Date" in blocks[1]["elements"][0]["text"]
    assert blocks[2]["type"] == "section"
    assert "5,591,639.99" in blocks[2]["fields"][0]["text"]
    assert "N/A (Live FX Required)" in blocks[4]["text"]["text"]

    fx_blocks = build_portfolio_pulse_blocks(mock_snapshot, mock_groww, fx_rate=Decimal("85.00"))
    assert "~$15,033.45" in fx_blocks[4]["text"]["text"]


def test_slack_watchdog_fail_closed_on_empty_snapshot():
    from services.portfolio.slack_watchdog import build_portfolio_pulse_blocks

    with pytest.raises(ValueError, match="Snapshot summary missing live indmoney_total_networth"):
        build_portfolio_pulse_blocks({}, {})


def test_sync_engine_quarantines_corrupt_snapshot(tmp_path):
    engine = IndMoneySyncEngine(storage_dir=tmp_path)
    engine.snapshots_file.write_text("{not valid json", encoding="utf-8")

    with pytest.raises(RuntimeError):
        engine.sync_from_payload(
            account_id="USER-CORRUPT-1",
            raw_holdings=[
                {
                    "symbol": "TCS",
                    "name": "Tata Consultancy Services Ltd",
                    "asset_type": "IND_STOCK",
                    "units": 1,
                    "avg_price": Decimal("3000.00"),
                    "current_price": Decimal("3500.00"),
                }
            ],
            snapshot_id="SNAP-CORRUPT-1",
        )

    quarantined = list(tmp_path.glob("*.corrupt.*.json"))
    assert len(quarantined) == 1
    assert not engine.snapshots_file.exists()

    engine.snapshots_file.write_text('{"unexpected": "object"}', encoding="utf-8")
    with pytest.raises(RuntimeError):
        engine.load_latest_snapshot("USER-CORRUPT-1")


def test_slack_watchdog_missing_credentials_fails_closed(monkeypatch):
    from services.portfolio import slack_watchdog

    monkeypatch.delenv("PORTFOLIO_SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("PORTFOLIO_SLACK_WEBHOOK_URL", raising=False)
    # Generic/VQ Slack tokens MUST be ignored to prevent cross-service drift
    monkeypatch.setenv("SLACK_BOT_TOKEN", "generic-vq-token-must-be-ignored")
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://example.invalid/generic-webhook")
    monkeypatch.setattr(slack_watchdog, "_get_keychain_secret", lambda _service_name: "")

    def _fail_if_called(*_args, **_kwargs):
        raise AssertionError("HTTP urlopen must not be called when dedicated credentials are missing")

    monkeypatch.setattr(slack_watchdog.urllib.request, "urlopen", _fail_if_called)

    ok, msg = slack_watchdog.post_portfolio_pulse()
    assert ok is False
    assert (
        msg
        == "Missing dedicated PORTFOLIO_SLACK_BOT_TOKEN / PORTFOLIO_SLACK_WEBHOOK_URL "
        "(refusing generic SLACK_BOT_TOKEN to prevent VQ/MetaScuba drift)"
    )


def test_slack_watchdog_blocks_non_portfolio_channels(monkeypatch):
    from services.portfolio import slack_watchdog

    monkeypatch.setenv("PORTFOLIO_SLACK_BOT_TOKEN", "dedicated-portfolio-token")
    monkeypatch.delenv("PORTFOLIO_SLACK_WEBHOOK_URL", raising=False)

    def _fail_if_called(*_args, **_kwargs):
        raise AssertionError("HTTP urlopen must not be called for non-portfolio channels")

    monkeypatch.setattr(slack_watchdog.urllib.request, "urlopen", _fail_if_called)

    for bad_channel in ("C0CBC1TMQM7", "#meta-scuba-ui-watchdog", "C99999999"):
        ok, msg = slack_watchdog.post_portfolio_pulse(channel=bad_channel)
        assert ok is False
        assert "Refusing non-portfolio channel" in msg
        assert bad_channel in msg


def test_slack_watchdog_dedicated_token_posts_to_portfolio_channel(tmp_path, monkeypatch):
    from services.portfolio import slack_watchdog

    monkeypatch.setenv("FDE_PORTFOLIO_STATE_DIR", str(tmp_path))
    (tmp_path / "unified_portfolio_snapshot.json").write_text(
        json.dumps(
            {
                "summary": {
                    "indmoney_total_networth": "5591639.99",
                    "kite_direct_equity_valuation": "530087.05",
                    "groww_direct_equity_valuation": "61841.10",
                    "groww_mutual_funds_valuation": "3314946.00",
                    "us_stocks_valuation": "793683.71",
                    "us_wallet_cash": "484159.88",
                    "gold_valuation": "125070.00",
                    "usd_inr_fx_rate": "84.4200",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PORTFOLIO_SLACK_BOT_TOKEN", "dedicated-portfolio-token")
    monkeypatch.delenv("PORTFOLIO_SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.setattr(slack_watchdog, "_get_keychain_secret", lambda _service_name: "")

    captured = {}

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return b'{"ok": true}'

    def _fake_urlopen(req, timeout=10):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp()

    monkeypatch.setattr(slack_watchdog.urllib.request, "urlopen", _fake_urlopen)

    ok, msg = slack_watchdog.post_portfolio_pulse()
    assert ok is True
    assert msg == "Pulse posted successfully"
    assert captured["url"] == "https://slack.com/api/chat.postMessage"
    assert captured["auth"] == "Bearer dedicated-portfolio-token"
    assert captured["body"]["channel"] == "C0CKZNZHQ5V"


def test_sync_engine_tax_lot_fifo_and_t_plus_1_lifecycle(tmp_path):
    engine = IndMoneySyncEngine(storage_dir=tmp_path)

    # 1. Record 2 buy lots (one >365 days ago for LTCG, one recent for STCG)
    lot1, jrn1 = engine.record_buy_lot(
        lot_id="LOT-OLD",
        instrument_id="TCS",
        trade_date=date(2025, 1, 1),
        settlement_date=date(2025, 1, 2),
        quantity=Decimal("10"),
        cost_basis_per_unit=Decimal("3000.00"),
    )
    lot2, jrn2 = engine.record_buy_lot(
        lot_id="LOT-NEW",
        instrument_id="TCS",
        trade_date=date(2026, 10, 1),
        settlement_date=date(2026, 10, 2),
        quantity=Decimal("10"),
        cost_basis_per_unit=Decimal("3500.00"),
    )
    assert lot1.remaining_quantity == Decimal("10.00")
    assert lot2.remaining_quantity == Decimal("10.00")
    assert jrn1.state == SettlementState.TRADE_DATE_T
    assert jrn2.journal_id == "JRN-BUY-LOT-NEW"
    assert engine.tax_lots_file.is_file()
    assert engine.journals_file.is_file()

    # 2. FIFO sell depleting LOT-OLD completely (LTCG) and part of LOT-NEW (STCG)
    receipts, sell_jrn = engine.record_sell_fifo(
        instrument_id="TCS",
        sell_quantity=Decimal("14"),
        sell_price_per_unit=Decimal("4000.00"),
        sell_date=date(2026, 11, 25),
        settlement_date=date(2026, 11, 26),
    )
    assert len(receipts) == 2
    assert receipts[0].lot_id == "LOT-OLD"
    assert receipts[0].quantity_sold == Decimal("10.00")
    assert receipts[0].holding_period_status == HoldingPeriodStatus.LONG_TERM
    assert receipts[0].realized_pnl == Decimal("10000.00")
    assert receipts[1].lot_id == "LOT-NEW"
    assert receipts[1].quantity_sold == Decimal("4.00")
    assert receipts[1].holding_period_status == HoldingPeriodStatus.SHORT_TERM
    assert receipts[1].realized_pnl == Decimal("2000.00")
    assert sell_jrn.state == SettlementState.TRADE_DATE_T

    # Oversell rejected atomically
    with pytest.raises(ValueError, match="Insufficient tax lot quantity"):
        engine.record_sell_fifo(
            instrument_id="TCS",
            sell_quantity=Decimal("99"),
            sell_price_per_unit=Decimal("4000.00"),
            sell_date=date(2026, 11, 25),
            settlement_date=date(2026, 11, 26),
        )

    # 3. Settle pending T+1 journal and verify Debits == Credits
    settled = engine.settle_pending_journal(sell_jrn.journal_id)
    assert settled.state == SettlementState.SETTLED_T_PLUS_1
    debits = sum((p.amount for p in settled.postings if p.direction == "DEBIT"), Decimal("0"))
    credits = sum((p.amount for p in settled.postings if p.direction == "CREDIT"), Decimal("0"))
    assert debits == credits == Decimal("56000.00")

    with pytest.raises(ValueError, match="Settlement journal not found"):
        engine.settle_pending_journal("JRN-DOES-NOT-EXIST")

    # 4. Corporate action SPLIT preserves total cost basis on remaining units
    pre_lots = [TaxLot(**r) for r in json.loads(engine.tax_lots_file.read_text(encoding="utf-8"))]
    pre_total_cost = sum((l.remaining_quantity * l.cost_basis_per_unit for l in pre_lots), Decimal("0"))

    split_lots = engine.apply_lot_corporate_action(
        instrument_id="TCS",
        action_type=CorporateActionType.SPLIT,
        ratio=Decimal("2"),
    )
    persisted_lots = [TaxLot(**r) for r in json.loads(engine.tax_lots_file.read_text(encoding="utf-8"))]
    assert len(split_lots) == len(persisted_lots) == 2
    post_total_cost = sum(
        (l.remaining_quantity * l.cost_basis_per_unit for l in persisted_lots), Decimal("0")
    )
    assert post_total_cost == pre_total_cost == Decimal("21000.00")
    new_lot = next(l for l in persisted_lots if l.lot_id == "LOT-NEW")
    assert new_lot.remaining_quantity == Decimal("12.00")
    assert new_lot.cost_basis_per_unit == Decimal("1750.0000")


def _fake_yahoo_json(closes: list[str], spot: str) -> str:
    raw_closes = ", ".join(closes)
    return (
        '{"chart": {"result": [{'
        f'"meta": {{"regularMarketPrice": {spot}}}, '
        f'"indicators": {{"quote": [{{"close": [{raw_closes}]}}]}}'
        '}], "error": null}}'
    )


def _make_fake_market_fetcher(
    vix: str = "13.9000",
    india_vix: str = "13.1000",
    ndx_spot: str = "20400.0000",
):
    fixtures = {
        "DGS10": "DATE,DGS10\n2026-11-26,4.1850\n",
        "WALCL": "DATE,WALCL\n2026-11-26,7050000\n",
        "WTREGEN": "DATE,WTREGEN\n2026-11-26,800000\n",
        "RRPONTSYD": "DATE,RRPONTSYD\n2026-11-26,350\n",
        "BAMLH0A0HYM2": "DATE,BAMLH0A0HYM2\n2026-11-26,3.20\n",
        "INR=X": _fake_yahoo_json(["84.10"] * 5, spot="84.4200"),
        "^VIX": _fake_yahoo_json(["13.50"] * 5, spot=vix),
        "^INDIAVIX": _fake_yahoo_json(["12.80"] * 5, spot=india_vix),
        "^NDX": _fake_yahoo_json(["19000.00"] * 200, spot=ndx_spot),
        "^NSEI": _fake_yahoo_json(["23000.00"] * 200, spot="24100.0000"),
        "BTC-USD": _fake_yahoo_json(["70000.00"] * 200, spot="92000.0000"),
    }

    def _fetcher(url: str) -> str:
        for key, body in fixtures.items():
            if key in url:
                return body
        raise AssertionError(f"Unexpected URL requested: {url}")

    return _fetcher


def test_sync_engine_sync_market_pillars_derives_from_snapshot(tmp_path):
    engine = IndMoneySyncEngine(storage_dir=tmp_path)
    fake_fetcher = _make_fake_market_fetcher()

    # Fail-closed when no snapshot exists and internal_book is omitted
    with pytest.raises(ValueError, match="No persisted snapshot found"):
        engine.sync_market_pillars(now_epoch=1_700_001_000, fetcher=fake_fetcher)

    # Persist snapshot with CASH + IND_STOCK (unrealized loss -> drawdown > 0)
    engine.sync_from_payload(
        account_id="USER-CIO-1",
        raw_holdings=[
            {
                "symbol": "TCS",
                "name": "Tata Consultancy Services Ltd",
                "asset_type": "IND_STOCK",
                "units": "10",
                "avg_price": "4000.00",
                "current_price": "3600.00",
            },
            {
                "symbol": "INR-CASH",
                "name": "Broker Cash",
                "asset_type": "CASH",
                "units": "1",
                "avg_price": "4000.00",
                "current_price": "4000.00",
            },
        ],
        snapshot_id="SNAP-CIO-1",
    )

    assessment = engine.sync_market_pillars(
        now_epoch=1_700_001_000,
        ttl_seconds=86400,
        fetcher=fake_fetcher,
    )
    assert isinstance(assessment, CIOMarketAssessment)
    assert assessment.composite_regime == MarketRegime.RISK_ON
    assert assessment.stress_level == StressLevel.NORMAL
    assert assessment.internal_book.total_nav_inr == Decimal("40000.00")
    assert assessment.internal_book.t_plus_1_cash_inr == Decimal("4000.00")
    assert assessment.internal_book.drawdown_pct == Decimal("9.09")
    assert assessment.internal_book.top_concentration_pct == Decimal("90.00")
    assert assessment.internal_book.debits_equal_credits is True
    assert assessment.internal_book.atomic_lock_verified is True
    assert assessment.concentration_alert is True
    assert "CONCENTRATION_ALERT" in assessment.action_flags
    assert (tmp_path / "cio_market_pillars.json").is_file()

    # Explicit internal_book overrides snapshot derivation
    explicit_book = InternalBookSyncPillar(
        total_nav_inr=Decimal("1000000.00"),
        t_plus_1_cash_inr=Decimal("50000.00"),
        drawdown_pct=Decimal("1.50"),
        top_concentration_pct=Decimal("12.00"),
        debits_equal_credits=True,
        atomic_lock_verified=True,
    )
    explicit_assessment = engine.sync_market_pillars(
        internal_book=explicit_book,
        now_epoch=1_700_001_500,
        fetcher=fake_fetcher,
    )
    assert explicit_assessment.internal_book == explicit_book
    assert explicit_assessment.concentration_alert is False


def test_slack_watchdog_with_market_pillars_and_loader(tmp_path, monkeypatch):
    from services.portfolio import slack_watchdog

    pillars_file = tmp_path / "cio_market_pillars.json"
    monkeypatch.setattr(slack_watchdog, "CIO_MARKET_PILLARS_FILE", pillars_file)

    # 1. Missing file -> None
    assert slack_watchdog.load_cio_market_pillars() is None

    # 2. Corrupt JSON -> quarantined + safe error dict
    pillars_file.write_text("{corrupt", encoding="utf-8")
    corrupt_res = slack_watchdog.load_cio_market_pillars()
    assert isinstance(corrupt_res, dict)
    assert "error" in corrupt_res
    assert not pillars_file.exists()
    assert len(list(tmp_path.glob("cio_market_pillars.corrupt.*.json"))) == 1

    # 3. Valid persisted CIO assessment -> loaded as Decimal-safe dict + rendered in Slack blocks
    engine = IndMoneySyncEngine(storage_dir=tmp_path)
    assessment = engine.sync_market_pillars(
        internal_book=InternalBookSyncPillar(
            total_nav_inr=Decimal("1000000.00"),
            t_plus_1_cash_inr=Decimal("50000.00"),
            drawdown_pct=Decimal("1.00"),
            top_concentration_pct=Decimal("15.00"),
            debits_equal_credits=True,
            atomic_lock_verified=True,
        ),
        now_epoch=1_700_001_000,
        fetcher=_make_fake_market_fetcher(vix="26.5000", india_vix="23.0000"),
    )
    assert assessment.composite_regime == MarketRegime.RISK_OFF

    loaded_pillars = slack_watchdog.load_cio_market_pillars()
    assert loaded_pillars is not None
    assert loaded_pillars["composite_regime"] == "RISK_OFF"
    assert isinstance(loaded_pillars["liquidity"]["usd_inr_spot"], str)

    mock_snapshot = {
        "summary": {
            "indmoney_total_networth": "5591639.99",
            "kite_direct_equity_valuation": "530087.05",
            "groww_direct_equity_valuation": "61841.10",
            "groww_mutual_funds_valuation": "3314946.00",
            "us_stocks_valuation": "793683.71",
            "us_wallet_cash": "484159.88",
            "gold_valuation": "125070.00",
        }
    }
    blocks = slack_watchdog.build_portfolio_pulse_blocks(
        mock_snapshot,
        {},
        market_pillars=loaded_pillars,
    )
    pillar_block = blocks[-1]
    assert pillar_block["type"] == "section"
    pillar_text = pillar_block["text"]["text"]
    assert "RISK_OFF" in pillar_text
    assert "CRITICAL" in pillar_text
    assert "84.4200" in pillar_text
    assert "4.1850%" in pillar_text
    assert "26.5000" in pillar_text
    assert "23.0000" in pillar_text
    assert "HEDGE_ALERT" in pillar_text


def test_resolve_writable_state_dir_env_override(tmp_path, monkeypatch):
    from services.portfolio.sync_engine import resolve_writable_state_dir

    env_dir = tmp_path / "env_state"
    monkeypatch.setenv("FDE_PORTFOLIO_STATE_DIR", str(env_dir))

    resolved = resolve_writable_state_dir(tmp_path / "unused_repo_state")
    assert resolved == env_dir
    assert env_dir.is_dir()

    engine = IndMoneySyncEngine()
    assert engine.storage_dir == env_dir


def test_resolve_writable_state_dir_readonly_fallback_and_migration(tmp_path, monkeypatch):
    from services.portfolio.sync_engine import resolve_writable_state_dir

    monkeypatch.delenv("FDE_PORTFOLIO_STATE_DIR", raising=False)
    fake_home = tmp_path / "fake_home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    ro_state = tmp_path / "ro_state"
    ro_state.mkdir()
    (ro_state / "portfolio_snapshots.json").write_text('[{"id": "snap-1"}]', encoding="utf-8")
    (ro_state / "unified_portfolio_snapshot.json").write_text('{"summary": {"indmoney_total_networth": "100.00"}}', encoding="utf-8")
    (ro_state / "groww_holdings.json").write_text('{"from": "repo"}', encoding="utf-8")
    (ro_state / "unrelated.txt").write_text("ignore", encoding="utf-8")

    fallback_dir = fake_home / ".fde_state" / "portfolio"
    fallback_dir.mkdir(parents=True)
    (fallback_dir / "groww_holdings.json").write_text('{"from": "existing_fallback"}', encoding="utf-8")

    ro_state.chmod(0o555)
    try:
        resolved = resolve_writable_state_dir(ro_state)
        assert resolved == fallback_dir
        assert (fallback_dir / "portfolio_snapshots.json").read_text(encoding="utf-8") == '[{"id": "snap-1"}]'
        assert (fallback_dir / "unified_portfolio_snapshot.json").read_text(encoding="utf-8") == '{"summary": {"indmoney_total_networth": "100.00"}}'
        assert (fallback_dir / "groww_holdings.json").read_text(encoding="utf-8") == '{"from": "existing_fallback"}'
        assert not (fallback_dir / "unrelated.txt").exists()
    finally:
        ro_state.chmod(0o755)


def test_slack_watchdog_env_and_fallback_state_dir(tmp_path, monkeypatch):
    from services.portfolio import slack_watchdog

    env_dir = tmp_path / "watchdog_env"
    env_dir.mkdir()
    (env_dir / "cio_market_pillars.json").write_text(
        '{"composite_regime": "RISK_ON", "stress_level": "NORMAL"}',
        encoding="utf-8",
    )
    monkeypatch.setenv("FDE_PORTFOLIO_STATE_DIR", str(env_dir))
    assert slack_watchdog.get_state_dir() == env_dir
    loaded_env = slack_watchdog.load_cio_market_pillars()
    assert loaded_env is not None
    assert loaded_env["composite_regime"] == "RISK_ON"

    monkeypatch.delenv("FDE_PORTFOLIO_STATE_DIR", raising=False)
    fake_home = tmp_path / "watchdog_home"
    fallback_dir = fake_home / ".fde_state" / "portfolio"
    fallback_dir.mkdir(parents=True)
    (fallback_dir / "cio_market_pillars.json").write_text(
        '{"composite_regime": "RISK_OFF", "stress_level": "ELEVATED"}',
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    empty_state = tmp_path / "empty_state"
    empty_state.mkdir()
    monkeypatch.setattr(slack_watchdog, "STATE_DIR", empty_state)
    monkeypatch.setattr(slack_watchdog, "_INITIAL_STATE_DIR", empty_state)
    monkeypatch.setattr(
        slack_watchdog,
        "CIO_MARKET_PILLARS_FILE",
        empty_state / "cio_market_pillars.json",
    )
    monkeypatch.setattr(
        slack_watchdog,
        "_INITIAL_CIO_MARKET_PILLARS_FILE",
        empty_state / "cio_market_pillars.json",
    )
    loaded_fallback = slack_watchdog.load_cio_market_pillars()
    assert loaded_fallback is not None
    assert loaded_fallback["composite_regime"] == "RISK_OFF"


def test_run_autonomous_pulse_pipeline_happy_and_lkg_fallback(tmp_path, monkeypatch):
    from services.portfolio import slack_watchdog

    engine = IndMoneySyncEngine(storage_dir=tmp_path)
    engine.sync_from_payload(
        account_id="USER-PULSE-1",
        raw_holdings=[
            {
                "symbol": "TCS",
                "name": "Tata Consultancy Services Ltd",
                "asset_type": "IND_STOCK",
                "units": "10",
                "avg_price": "3500.00",
                "current_price": "3600.00",
            },
            {
                "symbol": "INR-CASH",
                "name": "Broker Cash",
                "asset_type": "CASH",
                "units": "1",
                "avg_price": "5000.00",
                "current_price": "5000.00",
            },
        ],
        snapshot_id="SNAP-PULSE-1",
    )

    pulse_calls = []

    def fake_post_pulse():
        pulse_calls.append(True)
        return True, "Dispatched to #tuli-portfolio-pulse"

    monkeypatch.setattr(slack_watchdog, "post_portfolio_pulse", fake_post_pulse)

    # 1. Happy path: live/fake fetcher syncs 4 pillars + triggers Slack pulse
    res = engine.run_autonomous_pulse_pipeline(
        fetcher=_make_fake_market_fetcher(),
        notify_slack=True,
    )
    assert res == {
        "pillars_synced": True,
        "regime": "RISK_ON",
        "slack_ok": True,
        "slack_msg": "Dispatched to #tuli-portfolio-pulse",
    }
    assert len(pulse_calls) == 1
    assert (tmp_path / "cio_market_pillars.json").is_file()

    # 2. Fallback path: offline fetcher fails, LKG cio_market_pillars.json exists -> continues to Slack
    def offline_fetcher(url: str) -> str:
        raise RuntimeError("network offline")

    fallback_res = engine.run_autonomous_pulse_pipeline(
        fetcher=offline_fetcher,
        notify_slack=True,
    )
    assert fallback_res["pillars_synced"] is False
    assert "network offline" in fallback_res["pillars_error"]
    assert fallback_res["regime"] == "RISK_ON"
    assert fallback_res["slack_ok"] is True
    assert fallback_res["slack_msg"] == "Dispatched to #tuli-portfolio-pulse"
    assert len(pulse_calls) == 2

    # 3. Fail-closed path: no LKG file and offline fetcher fails -> aborts before Slack
    empty_engine = IndMoneySyncEngine(storage_dir=tmp_path / "no_lkg")
    abort_res = empty_engine.run_autonomous_pulse_pipeline(
        fetcher=offline_fetcher,
        notify_slack=True,
    )
    assert abort_res["pillars_synced"] is False
    assert abort_res["regime"] is None
    assert abort_res["slack_ok"] is False
    assert "No persisted snapshot found" in abort_res["pillars_error"]
    assert len(pulse_calls) == 2


def test_valuation_mf_reclassification_round_half_up_and_commodity_cash():
    holdings = [
        HoldingItem(
            holding_id="H-EQ",
            symbol="TCS",
            name="Tata Consultancy Services",
            asset_class=AssetClass.IND_STOCK,
            units=Decimal("10"),
            avg_price=Decimal("3000.00"),
            current_price=Decimal("3000.00"),
            invested_value=Decimal("30000.00"),
            current_value=Decimal("30000.00"),
            unrealized_pnl=Decimal("0.00"),
            unrealized_pnl_pct=Decimal("0.00"),
        ),
        HoldingItem(
            holding_id="H-LIQ",
            symbol="HDFC-LIQUID",
            name="HDFC Liquid Fund - Direct Growth",
            asset_class=AssetClass.MUTUAL_FUND,
            units=Decimal("10"),
            avg_price=Decimal("1000.00"),
            current_price=Decimal("1000.00"),
            invested_value=Decimal("10000.00"),
            current_value=Decimal("10000.00"),
            unrealized_pnl=Decimal("0.00"),
            unrealized_pnl_pct=Decimal("0.00"),
            sector="Liquid Debt",
        ),
        HoldingItem(
            holding_id="H-HYB",
            symbol="ICICI-BAL",
            name="ICICI Balanced Advantage Hybrid Fund",
            asset_class=AssetClass.MUTUAL_FUND,
            units=Decimal("10"),
            avg_price=Decimal("2000.00"),
            current_price=Decimal("2000.00"),
            invested_value=Decimal("20000.00"),
            current_value=Decimal("20000.00"),
            unrealized_pnl=Decimal("0.00"),
            unrealized_pnl_pct=Decimal("0.00"),
        ),
        HoldingItem(
            holding_id="H-GOLD",
            symbol="SGB-GOLD",
            name="Sovereign Gold Bond",
            asset_class=AssetClass.COMMODITY,
            units=Decimal("1"),
            avg_price=Decimal("15000.00"),
            current_price=Decimal("15000.00"),
            invested_value=Decimal("15000.00"),
            current_value=Decimal("15000.00"),
            unrealized_pnl=Decimal("0.00"),
            unrealized_pnl_pct=Decimal("0.00"),
        ),
        HoldingItem(
            holding_id="H-CASH",
            symbol="INR-CASH",
            name="Liquid Cash",
            asset_class=AssetClass.CASH,
            units=Decimal("1"),
            avg_price=Decimal("25000.00"),
            current_price=Decimal("25000.00"),
            invested_value=Decimal("25000.00"),
            current_value=Decimal("25000.00"),
            unrealized_pnl=Decimal("0.00"),
            unrealized_pnl_pct=Decimal("0.00"),
        ),
    ]
    snap = build_portfolio_snapshot("ACC-MF", "SNAP-MF-1", holdings)
    breakdown = compute_asset_breakdown(holdings)
    # Equity = 30k (TCS) + 10k (50% of 20k Hybrid) = 40k; Debt = 10k (Liquid) + 10k (50% Hybrid) = 20k
    assert breakdown.equity_value == Decimal("40000.00")
    assert breakdown.debt_value == Decimal("20000.00")
    assert breakdown.commodity_value == Decimal("15000.00")
    assert breakdown.cash_value == Decimal("25000.00")
    assert breakdown.pct_breakdown["commodity"] == Decimal("15.00")
    assert breakdown.pct_breakdown["cash"] == Decimal("25.00")
    assert sum(breakdown.pct_breakdown.values()) == Decimal("100.00")

    metrics = evaluate_portfolio_metrics(snap)
    # 40k / 60k = 66.66... -> ROUND_HALF_UP -> 67:33
    assert metrics.equity_debt_ratio == "67:33"

    # Explicit ROUND_HALF_UP tie test (1000 / 2000 -> 50:50, 1005 / 2000 -> 50.25 -> 50; 1010 / 2000 -> 50.5 -> 51)
    half_up_snap = build_portfolio_snapshot(
        "ACC-TIE",
        "SNAP-TIE-1",
        [
            HoldingItem(
                holding_id="TIE-EQ",
                symbol="EQ",
                name="Equity",
                asset_class=AssetClass.IND_STOCK,
                units=Decimal("1"),
                avg_price=Decimal("1010.00"),
                current_price=Decimal("1010.00"),
                invested_value=Decimal("1010.00"),
                current_value=Decimal("1010.00"),
                unrealized_pnl=Decimal("0.00"),
                unrealized_pnl_pct=Decimal("0.00"),
            ),
            HoldingItem(
                holding_id="TIE-DEBT",
                symbol="DEBT",
                name="Debt",
                asset_class=AssetClass.EPF,
                units=Decimal("1"),
                avg_price=Decimal("990.00"),
                current_price=Decimal("990.00"),
                invested_value=Decimal("990.00"),
                current_value=Decimal("990.00"),
                unrealized_pnl=Decimal("0.00"),
                unrealized_pnl_pct=Decimal("0.00"),
            ),
        ],
    )
    assert evaluate_portfolio_metrics(half_up_snap).equity_debt_ratio == "51:49"


def test_sync_engine_fail_closed_normalize_parse_float_and_journal_check(tmp_path):
    engine = IndMoneySyncEngine(storage_dir=tmp_path)

    # Fail-closed on missing or invalid units/price (no fabrication of 1 / 1.00)
    with pytest.raises(ValueError, match="units"):
        engine.normalize_indmoney_holding({"symbol": "TCS", "avg_price": "100", "current_price": "100"})
    with pytest.raises(ValueError, match="avg_price"):
        engine.normalize_indmoney_holding({"symbol": "TCS", "units": "5", "current_price": "100"})
    with pytest.raises(ValueError, match="current_price"):
        engine.normalize_indmoney_holding({"symbol": "TCS", "units": "5", "avg_price": "100"})
    with pytest.raises(ValueError, match="strictly positive"):
        engine.normalize_indmoney_holding({"symbol": "TCS", "units": "0", "avg_price": "100", "current_price": "100"})

    # parse_float=Decimal preserves exact JSON floats as Decimal
    raw_file = tmp_path / "float_test.json"
    raw_file.write_text('[{"price": 19.99}]', encoding="utf-8")
    loaded_rows = engine._read_json_list_locked(raw_file)
    assert isinstance(loaded_rows[0]["price"], Decimal)
    assert loaded_rows[0]["price"] == Decimal("19.99")

    # Unbalanced settlement_journals.json fails closed inside _derive_internal_book_from_latest_snapshot
    engine.sync_from_payload(
        account_id="ACC-JRN",
        raw_holdings=[
            {"symbol": "TCS", "asset_type": "IND_STOCK", "units": "10", "avg_price": "100.00", "current_price": "120.00"},
            {"symbol": "CASH", "asset_type": "CASH", "units": "1", "avg_price": "500.00", "current_price": "500.00"},
        ],
        snapshot_id="SNAP-JRN-1",
    )
    engine.journals_file.write_text(
        json.dumps(
            [
                {
                    "journal_id": "JRN-TAMPER",
                    "trade_date": "2026-11-25",
                    "settlement_date": "2026-11-26",
                    "state": "TRADE_DATE_T",
                    "postings": [
                        {"account_id": "A", "direction": "DEBIT", "amount": "100.00", "currency": "INR"},
                        {"account_id": "B", "direction": "CREDIT", "amount": "90.00", "currency": "INR"},
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="debits_equal_credits must be True"):
        engine._derive_internal_book_from_latest_snapshot()


def test_sync_engine_cio_valves_reconciliation_ttl_and_audit_chain(tmp_path):
    engine = IndMoneySyncEngine(storage_dir=tmp_path)

    # Multi-broker reconciliation (IndMoney mirrors Kite TCS + Groww PPFAS -> zero double-counting)
    snap, recon = engine.reconcile_and_sync_brokers(
        account_id="ACC-MULTI",
        kite_holdings=[
            {"tradingsymbol": "TCS", "isin": "INE467B01029", "quantity": 10, "average_price": "3000.00", "last_price": "3500.00", "exchange": "NSE"},
        ],
        groww_holdings=[
            {"schemeName": "PPFAS Flexi Cap Fund", "symbol": "PPFAS", "isin": "INF879O01027", "units": 100, "averagePrice": "80.00", "currentNav": "100.00"},
        ],
        indmoney_holdings=[
            {"symbol": "TCS", "isin": "INE467B01029", "units": 10, "avg_price": "3000.00", "current_price": "3500.00", "exchange": "NSE"},
            {"symbol": "INR-CASH", "asset_type": "CASH", "units": 1, "avg_price": "15000.00", "current_price": "15000.00", "exchange": "HDFC"},
            {"symbol": "AAPL", "asset_type": "US_STOCK", "units": 10, "avg_price": "100.00", "current_price": "120.00", "currency": "USD", "exchange": "NASDAQ"},
        ],
        snapshot_id="SNAP-MULTI-1",
    )
    assert recon.duplicates_eliminated == 1
    assert len(recon.holdings) == 4
    # Total = 35,000 (TCS) + 10,000 (PPFAS) + 15,000 (CASH) + 1,200 (AAPL) = 61,200 (not 96,200!)
    assert snap.total_networth == Decimal("61200.00")

    # Wire CIO valves evaluation
    cio_eval = engine.evaluate_cio_risk_valves(
        snapshot=snap,
        counterparty_map={"TCS": "ZERODHA", "PPFAS": "GROWW", "INR-CASH": "HDFC", "AAPL": "INDMONEY_US"},
        max_single_counterparty_pct=Decimal("60.00"),
        max_single_fx_pct=Decimal("60.00"),
        min_t1_pct=Decimal("10.00"),
    )
    assert cio_eval.all_valves_passed is True
    assert cio_eval.counterparty_caps.cap_passed is True
    assert cio_eval.currency_exposure.fx_cap_passed is True
    assert cio_eval.liquidity_waterfall.waterfall_passed is True

    # Snapshot TTL staleness guard
    fresh_now = snap.timestamp + timedelta(seconds=60)
    stale_now = snap.timestamp + timedelta(seconds=7200)
    assert engine.load_latest_snapshot("ACC-MULTI", max_age_seconds=3600, now=fresh_now) is not None
    with pytest.raises(ValueError, match="Stale portfolio snapshot"):
        engine.load_latest_snapshot("ACC-MULTI", max_age_seconds=3600, now=stale_now)

    # Audit log hash chain verification & fail-closed tamper detection
    ok, count, reason = engine.verify_audit_log()
    assert ok is True
    assert count >= 3
    assert reason is None

    lines = engine.audit_log_file.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[0])
    tampered["payload"]["total_networth"] = "9999999.00"
    lines[0] = json.dumps(tampered)
    engine.audit_log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Audit log integrity breach"):
        engine.assert_audit_log_valid()


def test_kite_and_groww_bridge_normalization_edge_cases(tmp_path):
    from services.portfolio.groww_bridge import normalize_groww_holding
    from services.portfolio.kite_bridge import normalize_kite_holding

    # Kite T1 quantity + close_price derived day_change + None last_price fallback to ltp
    kite_norm = normalize_kite_holding(
        {
            "tradingsymbol": "infy",
            "isin": "ine009a01021",
            "quantity": 0,
            "t1_quantity": 5,
            "average_price": "1400.00",
            "last_price": None,
            "ltp": "1500.00",
            "close_price": "1450.00",
        }
    )
    assert kite_norm["symbol"] == "INFY"
    assert kite_norm["units"] == Decimal("5")
    assert kite_norm["current_price"] == Decimal("1500.00")
    assert kite_norm["day_change"] == Decimal("250.00")

    # Negative day_change preserved
    kite_neg = normalize_kite_holding(
        {
            "tradingsymbol": "TCS",
            "quantity": 10,
            "average_price": "3000.00",
            "last_price": "2950.00",
            "day_change": "-500.00",
            "day_change_percentage": "-1.67",
        }
    )
    assert kite_neg["day_change"] == Decimal("-500.00")
    assert kite_neg["day_change_pct"] == Decimal("-1.67")

    with pytest.raises(ValueError, match="Boolean forbidden"):
        normalize_kite_holding({"tradingsymbol": "TCS", "quantity": True, "average_price": "100", "last_price": "100"})
    with pytest.raises(ValueError, match="Non-finite"):
        normalize_kite_holding({"tradingsymbol": "TCS", "quantity": "1", "average_price": "NaN", "last_price": "100"})

    # Groww MF using investedAmount fallback when averagePrice/averageNav absent
    groww_mf = normalize_groww_holding(
        {
            "schemeName": "Parag Parikh Flexi Cap Fund",
            "schemeCode": "PPFAS-FLEXI",
            "isin": "INF879O01027",
            "units": "100",
            "investedAmount": "8000.00",
            "currentNav": "105.00",
        }
    )
    assert groww_mf["asset_type"] == "MUTUAL_FUND"
    assert groww_mf["avg_price"] == Decimal("80.0000")
    assert groww_mf["current_price"] == Decimal("105.00")
    assert groww_mf["exchange"] == "BSE_MF"

    # Groww equity using nseScriptCode + closingPrice
    groww_eq = normalize_groww_holding(
        {
            "nseScriptCode": "reliance",
            "quantity": "10",
            "averagePrice": "2400.00",
            "closingPrice": "2950.00",
        }
    )
    assert groww_eq["symbol"] == "RELIANCE"
    assert groww_eq["asset_type"] == "IND_STOCK"

    with pytest.raises(ValueError, match="Boolean forbidden"):
        normalize_groww_holding({"symbol": "RELIANCE", "units": False, "averagePrice": "100", "ltp": "110"})

    # Cross-broker dedup even when IndMoney omits ISIN for Kite ISIN holding + price conflict detection
    engine = IndMoneySyncEngine(storage_dir=tmp_path)
    recon = engine.reconcile_multi_broker_holdings(
        kite_holdings=[
            {"tradingsymbol": "TCS", "isin": "INE467B01029", "quantity": 10, "t1_quantity": 2, "average_price": "3000.00", "last_price": "3500.00"},
        ],
        indmoney_holdings=[
            {"symbol": "TCS", "units": 12, "avg_price": "3000.00", "current_price": "3510.00", "exchange": "NSE"},
        ],
    )
    assert recon.duplicates_eliminated == 1
    assert len(recon.holdings) == 1
    assert recon.holdings[0].units == Decimal("12.00")
    assert len(recon.conflicts) == 1
    assert recon.conflicts[0]["conflict_type"] == "PRICE_MISMATCH"


def test_slack_watchdog_drift_alerting_against_golden_portfolio():
    from services.portfolio.slack_watchdog import (
        build_portfolio_pulse_blocks,
        evaluate_portfolio_drift_alerts,
        load_golden_portfolio_fixture,
    )

    golden = load_golden_portfolio_fixture()
    assert Decimal(str(golden["total_networth"])) == Decimal("1845000.00")

    # 1. Within drift band & concentration cap against golden baseline -> OK
    ok_report = evaluate_portfolio_drift_alerts(
        snapshot=golden,
        target_weights={"IND_STOCK": "35.00", "MUTUAL_FUND": "47.00", "EPF": "18.00"},
        drift_band_pct=Decimal("5.00"),
        max_concentration_pct=Decimal("30.00"),
        baseline_snapshot=golden,
        max_networth_drift_pct=Decimal("5.00"),
    )
    assert ok_report.drift_detected is False
    assert ok_report.severity == "OK"
    assert ok_report.networth_drift_pct == Decimal("0.00")

    # 2. Target weight drift beyond +/-5% -> WARN with deterministic rebalance orders
    warn_report = evaluate_portfolio_drift_alerts(
        snapshot=golden,
        target_weights={"IND_STOCK": "50.00", "MUTUAL_FUND": "30.00", "EPF": "20.00"},
        drift_band_pct=Decimal("5.00"),
        max_concentration_pct=Decimal("30.00"),
    )
    assert warn_report.drift_detected is True
    assert warn_report.severity == "WARN"
    assert any("ALLOCATION_DRIFT: SELL MUTUAL_FUND" in a for a in warn_report.alerts)
    assert any("ALLOCATION_DRIFT: BUY IND_STOCK" in a for a in warn_report.alerts)

    # 3. Concentration breach + baseline networth drift -> CRITICAL
    drifted_snap = json.loads(json.dumps(golden))
    drifted_snap["total_networth"] = "1500000.00"
    crit_report = evaluate_portfolio_drift_alerts(
        snapshot=drifted_snap,
        max_concentration_pct=Decimal("25.00"),
        baseline_snapshot=golden,
        max_networth_drift_pct=Decimal("10.00"),
    )
    assert crit_report.severity == "CRITICAL"
    assert any("NETWORTH_DRIFT" in a for a in crit_report.alerts)
    assert any("CONCENTRATION_BREACH: PPFAS-FLEXI" in a for a in crit_report.alerts)

    # 4. Slack Block Kit rendering directly from golden_portfolio.json with drift section
    blocks = build_portfolio_pulse_blocks(
        snapshot=golden,
        groww={},
        target_weights={"IND_STOCK": "50.00", "MUTUAL_FUND": "30.00", "EPF": "20.00"},
        drift_band_pct=Decimal("5.00"),
        max_concentration_pct=Decimal("30.00"),
        baseline_snapshot=golden,
    )
    rendered = json.dumps(blocks)
    assert "1,845,000.00" in rendered
    assert "Portfolio Drift & Guardrail Alerts" in rendered
    assert "ALLOCATION_DRIFT: SELL MUTUAL_FUND" in rendered


def test_portfolio_headless_cdp_bootstrap() -> None:
    from services.portfolio.cdp_bootstrap import ensure_headless_cdp

    captured = []
    ensure_headless_cdp(port=9222, runner=lambda cmd: captured.append(cmd))
    assert captured == [[
        "open",
        "-a",
        "Google Chrome",
        "--args",
        "--headless",
        "--remote-debugging-port=9222",
        "--user-data-dir=.citc/cdp_portfolio",
    ]]


def test_portfolio_slo_json_pass_exit_0_and_breach_fail_closed_exit_1(tmp_path: Path) -> None:
    from unittest.mock import patch

    from services.portfolio.portfolio_engine import (
        execute_portfolio_valuation,
        main as portfolio_main,
    )
    from services.portfolio.slo_budget import (
        PortfolioSLOBudgetEnforcer,
        SLOBudgetExceededError,
        load_slo_spec,
    )

    spec = load_slo_spec()
    assert spec.service == "portfolio"
    assert len(spec.slo_targets) == 3

    golden_path = FIXTURES_DIR / "golden_portfolio.json"
    snapshot = PortfolioSnapshot(**json.loads(golden_path.read_text(encoding="utf-8")))

    # 1. Golden portfolio passes all slo.json invariants -> Exit 0
    enforcer_ok = PortfolioSLOBudgetEnforcer(spec=spec)
    exit_ok, _, violations_ok = execute_portfolio_valuation(snapshot, slo_enforcer=enforcer_ok)
    assert exit_ok == 0
    assert violations_ok == []
    report_ok = enforcer_ok.enforce(fail_on_breach=True)
    assert report_ok.compliant is True
    assert report_ok.exit_code == 0

    # 2. Double-entry imbalance breaches slo.json -> Exit 1 fail-closed
    imbalanced = snapshot.model_copy(update={"total_networth": Decimal("1900000.00")})
    enforcer_bad = PortfolioSLOBudgetEnforcer(spec=spec)
    exit_bad, _, violations_bad = execute_portfolio_valuation(imbalanced, slo_enforcer=enforcer_bad)
    assert exit_bad == 1
    assert any("double-entry" in v.lower() or "slo" in v.lower() for v in violations_bad)
    with pytest.raises(SLOBudgetExceededError) as exc_info:
        enforcer_bad.enforce(fail_on_breach=True)
    assert exc_info.value.exit_code == 1
    assert "double_entry_balance_ratio" in exc_info.value.report.breached_slos

    # 3. CLI main enforces slo.json: Exit 0 on golden, Exit 1 on SLO breach
    out_ok = tmp_path / "ok_report.json"
    assert portfolio_main(["--snapshot-file", str(golden_path), "--output-file", str(out_ok), "--repo-root", str(tmp_path)]) == 0
    out_payload = json.loads(out_ok.read_text(encoding="utf-8"))
    assert out_payload["slo_report"]["compliant"] is True
    assert out_payload["slo_report"]["exit_code"] == 0

    imbalanced_file = tmp_path / "imbalanced.json"
    imbalanced_data = json.loads(golden_path.read_text(encoding="utf-8"))
    imbalanced_data["total_invested"] = "1600000.00"
    imbalanced_file.write_text(json.dumps(imbalanced_data), encoding="utf-8")
    out_bad = tmp_path / "bad_report.json"
    assert portfolio_main(["--snapshot-file", str(imbalanced_file), "--output-file", str(out_bad), "--repo-root", str(tmp_path)]) == 1
    bad_payload = json.loads(out_bad.read_text(encoding="utf-8"))
    assert bad_payload["slo_report"]["compliant"] is False
    assert bad_payload["slo_report"]["exit_code"] == 1

    # 4. Explicit zero-float / FIFO SLO breach on enforcer forces CLI Exit 1
    breached_enforcer = PortfolioSLOBudgetEnforcer(spec=spec)
    breached_enforcer.record_zero_float_compliance(False)
    with patch("services.portfolio.portfolio_engine.PortfolioSLOBudgetEnforcer", return_value=breached_enforcer):
        assert portfolio_main(["--snapshot-file", str(golden_path), "--repo-root", str(tmp_path)]) == 1


def test_resolve_portfolio_pulse_channel_dynamic_and_allowlist_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TDD + Negative: resolve_portfolio_pulse_channel resolves config/env/keychain and enforces allowlist."""
    from unittest.mock import patch
    from services.portfolio.slack_watchdog import (
        DEFAULT_CHANNEL_ID,
        post_portfolio_pulse,
        resolve_portfolio_pulse_channel,
    )

    monkeypatch.delenv("PORTFOLIO_SLACK_CHANNEL", raising=False)
    with patch("services.portfolio.slack_watchdog._get_keychain_secret", return_value=""):
        assert resolve_portfolio_pulse_channel(repo_root=tmp_path) == DEFAULT_CHANNEL_ID

        agents_dir = tmp_path / ".agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        (agents_dir / "slack_config.json").write_text(
            json.dumps({"channels": {"portfolio": "C_AGENTS_PORTFOLIO"}}),
            encoding="utf-8",
        )
        assert resolve_portfolio_pulse_channel(repo_root=tmp_path) == "C_AGENTS_PORTFOLIO"

        monkeypatch.setenv("PORTFOLIO_SLACK_CHANNEL", "C_ENV_PORTFOLIO")
        assert resolve_portfolio_pulse_channel(repo_root=tmp_path) == "C_ENV_PORTFOLIO"

    # Negative: unauthorized channel still fails closed
    ok, msg = post_portfolio_pulse(channel="C_UNAUTHORIZED_999")
    assert ok is False
    assert "Refusing non-portfolio channel" in msg

