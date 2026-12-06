# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic unit tests (positive + negative) for CIO 5 Deterministic Valves."""

from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import pytest

from services.portfolio.cio_valves import (
    CorporateActionType,
    CounterpartyCapReport,
    CurrencyExposureReport,
    DerivativePosition,
    HoldingPeriodStatus,
    LedgerPosting,
    LiquidityTier,
    LiquidityWaterfallReport,
    PortfolioRiskGuardrailsReport,
    RebalancePlan,
    SettlementJournal,
    SettlementState,
    TaxLot,
    apply_corporate_action,
    compute_dividend_payout,
    compute_fx_pnl,
    compute_max_drawdown_pct,
    compute_rebalance_plan,
    compute_transaction_charges,
    compute_xirr,
    create_t_plus_1_journal,
    deplete_tax_lots_fifo,
    evaluate_counterparty_caps,
    evaluate_currency_exposure,
    evaluate_liquidity_waterfall,
    evaluate_portfolio_risk_guardrails,
    get_long_term_holding_days,
    quantize_for_asset,
    settle_journal_t_plus_1,
)


def test_valve1_fx_pnl_realized_and_unrealized() -> None:
    unr = compute_fx_pnl(
        quantity=Decimal("10"),
        buy_price_local=Decimal("100.00"),
        current_or_sell_price_local=Decimal("100.00"),
        buy_fx_rate=Decimal("83.00"),
        spot_or_sell_fx_rate=Decimal("84.50"),
        is_realized=False,
    )
    assert unr.unrealized_fx_pnl == Decimal("1500.00")
    assert unr.realized_fx_pnl == Decimal("0.00")

    real = compute_fx_pnl(
        quantity=Decimal("10"),
        buy_price_local=Decimal("100.00"),
        current_or_sell_price_local=Decimal("110.00"),
        buy_fx_rate=Decimal("83.00"),
        spot_or_sell_fx_rate=Decimal("85.00"),
        is_realized=True,
    )
    assert real.realized_fx_pnl == Decimal("2000.00")
    assert real.unrealized_fx_pnl == Decimal("0.00")

    with pytest.raises(ValueError):
        compute_fx_pnl(Decimal("1"), Decimal("10"), Decimal("10"), Decimal("0"), Decimal("84"), False)


def test_valve2_tax_lot_fifo_and_oversell_reject() -> None:
    lots = [
        TaxLot(
            lot_id="LOT-2",
            instrument_id="INS-AAPL",
            open_date=date(2026, 6, 1),
            original_quantity=Decimal("10"),
            remaining_quantity=Decimal("10"),
            cost_basis_per_unit=Decimal("200.00"),
        ),
        TaxLot(
            lot_id="LOT-1",
            instrument_id="INS-AAPL",
            open_date=date(2025, 1, 1),
            original_quantity=Decimal("5"),
            remaining_quantity=Decimal("5"),
            cost_basis_per_unit=Decimal("150.00"),
        ),
    ]
    updated, receipts = deplete_tax_lots_fifo(
        lots=lots,
        sell_quantity=Decimal("7"),
        sell_price_per_unit=Decimal("220.00"),
        sell_date=date(2026, 11, 1),
    )
    assert receipts[0].lot_id == "LOT-1"
    assert receipts[0].holding_period_status == HoldingPeriodStatus.LONG_TERM
    assert receipts[0].realized_pnl == Decimal("350.00")
    assert receipts[1].lot_id == "LOT-2"
    assert receipts[1].holding_period_status == HoldingPeriodStatus.SHORT_TERM
    assert receipts[1].realized_pnl == Decimal("40.00")
    assert sum(l.remaining_quantity for l in updated) == Decimal("8.00")

    with pytest.raises(ValueError, match="Insufficient tax lot quantity"):
        deplete_tax_lots_fifo(lots, Decimal("99"), Decimal("220"), date(2026, 11, 1))


def test_valve3_t_plus_1_double_entry_and_unbalanced_reject() -> None:
    j_t = create_t_plus_1_journal(
        journal_id="JRN-01",
        trade_date=date(2026, 11, 25),
        settlement_date=date(2026, 11, 26),
        asset_account="NSE_EQUITY_ASSET",
        amount=Decimal("50000.00"),
    )
    assert j_t.state == SettlementState.TRADE_DATE_T
    j_settled = settle_journal_t_plus_1(j_t)
    assert j_settled.state == SettlementState.SETTLED_T_PLUS_1

    with pytest.raises(ValueError, match="Double-Entry breach"):
        SettlementJournal(
            journal_id="JRN-BAD",
            trade_date=date(2026, 11, 25),
            settlement_date=date(2026, 11, 26),
            state=SettlementState.TRADE_DATE_T,
            postings=[
                LedgerPosting(account_id="A", direction="DEBIT", amount=Decimal("100.00")),
                LedgerPosting(account_id="B", direction="CREDIT", amount=Decimal("99.99")),
            ],
        )


def test_valve4_crypto_satoshi_and_derivative_multiplier() -> None:
    btc_units = quantize_for_asset(Decimal("0.123456789"), precision=8)
    assert btc_units == Decimal("0.12345679")

    pos = DerivativePosition(
        symbol="NIFTY26NOVFUT",
        units=Decimal("2"),
        price=Decimal("24000.00"),
        contract_multiplier=Decimal("25"),
        notional_value=Decimal("1200000.00"),
        margin_blocked=Decimal("150000.00"),
    )
    assert pos.notional_value == Decimal("1200000.00")

    with pytest.raises(ValueError, match="Notional mismatch"):
        DerivativePosition(
            symbol="NIFTY26NOVFUT",
            units=Decimal("2"),
            price=Decimal("24000.00"),
            contract_multiplier=Decimal("25"),
            notional_value=Decimal("999.00"),
            margin_blocked=Decimal("150000.00"),
        )


def test_valve5_corporate_action_split_preserves_cost_basis() -> None:
    lot = TaxLot(
        lot_id="LOT-SPLIT",
        instrument_id="INS-NVDA",
        open_date=date(2025, 1, 1),
        original_quantity=Decimal("10"),
        remaining_quantity=Decimal("10"),
        cost_basis_per_unit=Decimal("1000.00"),
    )
    split_lot = apply_corporate_action(lot, CorporateActionType.SPLIT, Decimal("10"))
    assert split_lot.remaining_quantity == Decimal("100.00")
    assert split_lot.cost_basis_per_unit == Decimal("100.0000")
    assert split_lot.remaining_quantity * split_lot.cost_basis_per_unit == Decimal("10000.00")


def test_cp4_counterparty_caps_pass_breach_and_negative() -> None:
    passed: CounterpartyCapReport = evaluate_counterparty_caps(
        {
            "ZERODHA": Decimal("350000.00"),
            "GROWW": Decimal("350000.00"),
            "HDFC_BANK": Decimal("300000.00"),
        }
    )
    assert passed.cap_passed is True
    assert passed.breached_counterparties == []
    assert passed.counterparty_pcts["ZERODHA"] == Decimal("35.00")
    assert passed.total_exposure_inr == Decimal("1000000.00")

    breached = evaluate_counterparty_caps(
        {
            "ZERODHA": Decimal("450000.00"),
            "GROWW": Decimal("550000.00"),
        },
        max_single_pct=Decimal("40.00"),
    )
    assert breached.cap_passed is False
    assert breached.breached_counterparties == ["ZERODHA", "GROWW"]

    with pytest.raises(ValueError, match="empty"):
        evaluate_counterparty_caps({})
    with pytest.raises(ValueError, match="strictly positive"):
        evaluate_counterparty_caps({"ZERODHA": Decimal("0.00")})
    with pytest.raises(ValueError, match="Negative exposure"):
        evaluate_counterparty_caps({"ZERODHA": Decimal("-1.00"), "GROWW": Decimal("100.00")})


def test_cp4_currency_exposure_pass_breach_and_negative() -> None:
    inr_heavy: CurrencyExposureReport = evaluate_currency_exposure(
        {
            "INR": Decimal("800000.00"),
            "USD": Decimal("200000.00"),
        }
    )
    assert inr_heavy.fx_cap_passed is True
    assert inr_heavy.breached_currencies == []
    assert inr_heavy.currency_pcts["INR"] == Decimal("80.00")
    assert inr_heavy.currency_pcts["USD"] == Decimal("20.00")

    fx_breach = evaluate_currency_exposure(
        {
            "INR": Decimal("300000.00"),
            "USD": Decimal("700000.00"),
        },
        max_single_fx_pct=Decimal("60.00"),
    )
    assert fx_breach.fx_cap_passed is False
    assert fx_breach.breached_currencies == ["USD"]

    with pytest.raises(ValueError, match="empty"):
        evaluate_currency_exposure({})
    with pytest.raises(ValueError, match="strictly positive"):
        evaluate_currency_exposure({"INR": Decimal("0")})
    with pytest.raises(ValueError, match="Negative exposure"):
        evaluate_currency_exposure({"USD": Decimal("-10.00")})


def test_cp4_liquidity_waterfall_pass_breach_and_negative() -> None:
    healthy: LiquidityWaterfallReport = evaluate_liquidity_waterfall(
        {
            LiquidityTier.T_PLUS_1: Decimal("150000.00"),
            LiquidityTier.T_PLUS_7: Decimal("550000.00"),
            LiquidityTier.ILLIQUID: Decimal("300000.00"),
        }
    )
    assert healthy.waterfall_passed is True
    assert healthy.t1_pct == Decimal("15.00")
    assert healthy.t7_pct == Decimal("55.00")
    assert healthy.illiquid_pct == Decimal("30.00")
    assert healthy.t1_pct + healthy.t7_pct + healthy.illiquid_pct == Decimal("100.00")

    illiquid_breach = evaluate_liquidity_waterfall(
        {
            LiquidityTier.T_PLUS_1: Decimal("50000.00"),
            LiquidityTier.T_PLUS_7: Decimal("450000.00"),
            LiquidityTier.ILLIQUID: Decimal("500000.00"),
        },
        min_t1_pct=Decimal("10.00"),
    )
    assert illiquid_breach.waterfall_passed is False
    assert illiquid_breach.t1_pct == Decimal("5.00")

    with pytest.raises(ValueError, match="empty"):
        evaluate_liquidity_waterfall({})
    with pytest.raises(ValueError, match="strictly positive"):
        evaluate_liquidity_waterfall({LiquidityTier.T_PLUS_1: Decimal("0")})
    with pytest.raises(ValueError, match="Negative exposure"):
        evaluate_liquidity_waterfall({LiquidityTier.ILLIQUID: Decimal("-50.00")})


def test_cp5_rebalance_plan_drift_band_and_negative_guards() -> None:
    # Within +/-5% drift band -> no orders
    balanced = compute_rebalance_plan(
        holdings={"TCS": Decimal("52000.00"), "INFY": Decimal("48000.00")},
        target_weights={"TCS": Decimal("50.00"), "INFY": Decimal("50.00")},
        drift_band_pct=Decimal("5.00"),
    )
    assert isinstance(balanced, RebalancePlan)
    assert balanced.rebalance_required is False
    assert balanced.orders == []

    # Outside drift band -> deterministic SELL before BUY
    drifted = compute_rebalance_plan(
        holdings=[
            {"symbol": "TCS", "asset_class": "IND_STOCK", "current_value": Decimal("70000.00"), "current_price": Decimal("3500.00")},
            {"symbol": "INFY", "asset_class": "IND_STOCK", "current_value": Decimal("30000.00"), "current_price": Decimal("1500.00")},
        ],
        target_weights={"TCS": Decimal("50.00"), "INFY": Decimal("50.00")},
        drift_band_pct=Decimal("5.00"),
    )
    assert drifted.rebalance_required is True
    assert len(drifted.orders) == 2
    assert drifted.orders[0].action == "SELL"
    assert drifted.orders[0].instrument == "TCS"
    assert drifted.orders[0].order_amount_inr == Decimal("20000.00")
    assert drifted.orders[1].action == "BUY"
    assert drifted.orders[1].instrument == "INFY"
    assert drifted.orders[1].order_amount_inr == Decimal("20000.00")
    assert drifted.orders[1].estimated_units == Decimal("13.333")

    with pytest.raises(ValueError, match="100.00%"):
        compute_rebalance_plan({"TCS": Decimal("100")}, {"TCS": Decimal("80.00")})
    with pytest.raises(ValueError, match="must sum to exactly 100.00%"):
        compute_rebalance_plan({"TCS": Decimal("100")}, {"TCS": Decimal("50.00"), "INFY": Decimal("50.04")})
    with pytest.raises(ValueError, match="empty"):
        compute_rebalance_plan({}, {"TCS": Decimal("100.00")})


def test_cp5_max_drawdown_and_xirr_deterministic() -> None:
    dd = compute_max_drawdown_pct(
        [Decimal("100"), Decimal("120"), Decimal("90"), Decimal("110")]
    )
    assert dd == Decimal("25.00")
    assert compute_max_drawdown_pct([Decimal("100"), Decimal("105"), Decimal("120")]) == Decimal("0.00")

    with pytest.raises(ValueError, match="empty"):
        compute_max_drawdown_pct([])
    with pytest.raises(ValueError, match="strictly positive"):
        compute_max_drawdown_pct([Decimal("100"), Decimal("0")])

    # Exact 10% 1-year return (365 days)
    xirr_10 = compute_xirr(
        [
            (date(2025, 1, 1), Decimal("-1000.00")),
            (date(2026, 1, 1), Decimal("1100.00")),
        ]
    )
    assert xirr_10 == Decimal("0.1000")
    xirr_pct = compute_xirr(
        [
            (date(2025, 1, 1), Decimal("-1000.00")),
            (date(2026, 1, 1), Decimal("1100.00")),
        ],
        as_percentage=True,
    )
    assert xirr_pct == Decimal("10.0000")

    with pytest.raises(ValueError, match="negative and one positive"):
        compute_xirr([(date(2025, 1, 1), Decimal("-100")), (date(2026, 1, 1), Decimal("-200"))])
    with pytest.raises(ValueError, match="at least 1 day"):
        compute_xirr([(date(2025, 1, 1), Decimal("-100")), (date(2025, 1, 1), Decimal("110"))])

    # Adaptive expansion: Hyper-growth return (>1000.0)
    xirr_hyper = compute_xirr(
        [
            (date(2026, 1, 1), Decimal("-1000.00")),
            (date(2026, 1, 31), Decimal("100000.00")),
        ]
    )
    assert xirr_hyper > Decimal("1000.0")

    # Adaptive expansion: Hyper-distressed return (approaching -1.0)
    xirr_distressed = compute_xirr(
        [
            (date(2026, 1, 1), Decimal("-100000.00")),
            (date(2026, 1, 31), Decimal("1.00")),
        ]
    )
    assert xirr_distressed == Decimal("-1.0000")


def test_tax_holding_period_by_asset_class_fees_and_dividend() -> None:
    assert get_long_term_holding_days("EQUITY") == 365
    assert get_long_term_holding_days("US_STOCK") == 730
    assert get_long_term_holding_days("DEBT_MF") == 1095

    with pytest.raises(ValueError, match="Unknown tax asset_class"):
        get_long_term_holding_days("UNKNOWN_EXOTIC")

    # Held 500 days: LONG_TERM for EQUITY (365d), SHORT_TERM for US_STOCK (730d) & DEBT_MF (1095d)
    lot = TaxLot(
        lot_id="LOT-ASSET-1",
        instrument_id="INS-TEST",
        open_date=date(2025, 1, 1),
        original_quantity=Decimal("10"),
        remaining_quantity=Decimal("10"),
        cost_basis_per_unit=Decimal("100.00"),
    )
    sell_dt = date(2026, 5, 16)  # 500 days after 2025-01-01
    _, eq_rec = deplete_tax_lots_fifo([lot], Decimal("5"), Decimal("150.00"), sell_dt, asset_class="EQUITY")
    _, us_rec = deplete_tax_lots_fifo([lot], Decimal("5"), Decimal("150.00"), sell_dt, asset_class="US_STOCK")
    _, debt_rec = deplete_tax_lots_fifo([lot], Decimal("5"), Decimal("150.00"), sell_dt, asset_class="DEBT_MF")
    assert eq_rec[0].holding_period_status == HoldingPeriodStatus.LONG_TERM
    assert us_rec[0].holding_period_status == HoldingPeriodStatus.SHORT_TERM
    assert debt_rec[0].holding_period_status == HoldingPeriodStatus.SHORT_TERM

    # Charges & exit load before 365 days vs after 365 days
    early_charges = compute_transaction_charges(
        gross_value=Decimal("10000.00"),
        held_days=100,
        stt_rate=Decimal("0.001"),
        brokerage=Decimal("20.00"),
        exit_load_rate=Decimal("0.01"),
        exit_load_days=365,
    )
    assert early_charges.stt == Decimal("10.00")
    assert early_charges.brokerage == Decimal("20.00")
    assert early_charges.exit_load == Decimal("100.00")
    assert early_charges.total_charges == Decimal("130.00")
    assert early_charges.net_proceeds == Decimal("9870.00")

    _, net_rec = deplete_tax_lots_fifo(
        [lot],
        sell_quantity=Decimal("10"),
        sell_price_per_unit=Decimal("120.00"),
        sell_date=date(2025, 6, 1),  # 151 days < 365
        stt_rate=Decimal("0.001"),
        brokerage=Decimal("20.00"),
        exit_load_rate=Decimal("0.01"),
        exit_load_days=365,
    )
    # Gross PnL = 200.00; charges = 1.20 (STT) + 20.00 (brokerage) + 12.00 (1% exit load) = 33.20
    assert net_rec[0].gross_realized_pnl == Decimal("200.00")
    assert net_rec[0].total_charges == Decimal("33.20")
    assert net_rec[0].realized_pnl == Decimal("166.80")

    # DIVIDEND corporate action (cash + DRIP reinvestment) & TDS payout
    cash_div_lot = apply_corporate_action(lot, CorporateActionType.DIVIDEND, Decimal("5.00"))
    assert cash_div_lot.accumulated_dividend == Decimal("50.00")
    assert cash_div_lot.remaining_quantity == Decimal("10.00")

    drip_lot = apply_corporate_action(
        lot, CorporateActionType.DIVIDEND, Decimal("10.00"), reinvest_price=Decimal("100.00")
    )
    assert drip_lot.accumulated_dividend == Decimal("100.00")
    assert drip_lot.remaining_quantity == Decimal("11.00")

    payout = compute_dividend_payout(lot, Decimal("10.00"), tds_rate=Decimal("0.10"))
    assert payout.gross_dividend == Decimal("100.00")
    assert payout.tds_withheld == Decimal("10.00")
    assert payout.net_dividend == Decimal("90.00")


def test_cio_valves_nan_bool_case_normalization_and_multileg_settlement() -> None:
    with pytest.raises(TypeError, match="Boolean"):
        quantize_for_asset(True, 2)
    with pytest.raises(ValueError, match="Non-finite"):
        quantize_for_asset(Decimal("NaN"), 2)
    with pytest.raises(ValueError, match="Non-finite"):
        evaluate_counterparty_caps({"ZERODHA": Decimal("Infinity")})
    with pytest.raises(ValueError, match="empty"):
        evaluate_counterparty_caps({"   ": Decimal("100.00")})

    # Mixed-case counterparty and currency keys must aggregate and enforce caps
    cp_rep = evaluate_counterparty_caps(
        {"zerodha": Decimal("300.00"), "ZERODHA": Decimal("350.00"), "GROWW": Decimal("350.00")},
        max_single_pct=Decimal("40.00"),
    )
    assert cp_rep.cap_passed is False
    assert cp_rep.breached_counterparties == ["ZERODHA"]
    assert cp_rep.counterparty_pcts["ZERODHA"] == Decimal("65.00")

    fx_rep = evaluate_currency_exposure(
        {"usd": Decimal("350.00"), "USD": Decimal("350.00"), "INR": Decimal("300.00")},
        max_single_fx_pct=Decimal("60.00"),
    )
    assert fx_rep.fx_cap_passed is False
    assert fx_rep.breached_currencies == ["USD"]
    assert fx_rep.currency_pcts["USD"] == Decimal("70.00")

    # Multi-leg SettlementJournal sums all DEBIT legs and rejects mixed currencies
    multi_leg = SettlementJournal(
        journal_id="JRN-MULTI",
        trade_date=date(2026, 11, 25),
        settlement_date=date(2026, 11, 26),
        state=SettlementState.TRADE_DATE_T,
        postings=[
            LedgerPosting(account_id="ASSET_TCS", direction="DEBIT", amount=Decimal("900.00")),
            LedgerPosting(account_id="STT_EXPENSE", direction="DEBIT", amount=Decimal("100.00")),
            LedgerPosting(account_id="DUE_TO_BROKER_CLEARING", direction="CREDIT", amount=Decimal("1000.00")),
        ],
    )
    settled = settle_journal_t_plus_1(multi_leg)
    assert settled.postings[0].amount == Decimal("1000.00")
    assert settled.postings[1].amount == Decimal("1000.00")

    mixed_ccy = SettlementJournal(
        journal_id="JRN-MIX",
        trade_date=date(2026, 11, 25),
        settlement_date=date(2026, 11, 26),
        state=SettlementState.TRADE_DATE_T,
        postings=[
            LedgerPosting(account_id="A", direction="DEBIT", amount=Decimal("100.00"), currency="USD"),
            LedgerPosting(account_id="B", direction="CREDIT", amount=Decimal("100.00"), currency="INR"),
        ],
    )
    with pytest.raises(ValueError, match="mixed currencies"):
        settle_journal_t_plus_1(mixed_ccy)


def test_evaluate_portfolio_risk_guardrails_against_golden_fixture() -> None:
    fixture_path = Path(__file__).resolve().parent / "fixtures" / "golden_portfolio.json"
    golden = json.loads(fixture_path.read_text(encoding="utf-8"), parse_float=Decimal)
    holdings = golden["holdings"]

    # Golden portfolio has 0% T+1 cash, max single holding PPFAS-FLEXI=28.46%, 100% INR
    report: PortfolioRiskGuardrailsReport = evaluate_portfolio_risk_guardrails(
        holdings=holdings,
        counterparty_map={"RELIANCE": "ZERODHA", "HDFCBANK": "ZERODHA", "PPFAS-FLEXI": "GROWW", "UTI-NIFTY50": "GROWW", "EPF-CORPUS": "EPFO"},
        max_holding_pct=Decimal("30.00"),
        max_single_counterparty_pct=Decimal("50.00"),
        max_single_fx_pct=Decimal("60.00"),
        min_t1_pct=Decimal("0.00"),
    )
    assert report.passed is True
    assert report.violations == []
    assert report.total_portfolio_inr == Decimal("1845000.00")

    # Tighter concentration (25%) and 10% T+1 liquidity floor both trip violations
    strict_report = evaluate_portfolio_risk_guardrails(
        holdings=holdings,
        counterparty_map={"RELIANCE": "ZERODHA", "HDFCBANK": "ZERODHA", "PPFAS-FLEXI": "GROWW", "UTI-NIFTY50": "GROWW", "EPF-CORPUS": "EPFO"},
        max_holding_pct=Decimal("25.00"),
        max_single_counterparty_pct=Decimal("40.00"),
        min_t1_pct=Decimal("10.00"),
    )
    assert strict_report.passed is False
    assert "PPFAS-FLEXI" in strict_report.concentration_breaches
    assert any("Counterparty cap breach: GROWW" in v for v in strict_report.violations)
    assert any("Liquidity T+1 floor breach" in v for v in strict_report.violations)
