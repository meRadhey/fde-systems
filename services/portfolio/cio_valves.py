# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Alphabet CIO & Corporate Treasury 5 Deterministic Valves for //services/portfolio."""

from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

from pydantic import BaseModel, Field, model_validator


# ---------------------------------------------------------------------------
# Valve 4: Crypto (8-decimal Satoshi) & Derivatives (contract_multiplier)
# ---------------------------------------------------------------------------
def _ensure_finite_decimal(val: Decimal | int | str, field_name: str = "value") -> Decimal:
    """Converts a value to a finite Decimal; rejects bool and NaN/Infinity."""
    if isinstance(val, bool):
        raise TypeError(f"Boolean value forbidden for {field_name}")
    try:
        d = val if isinstance(val, Decimal) else Decimal(str(val))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid Decimal for {field_name}: {val!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Non-finite Decimal forbidden for {field_name}: {val!r}")
    return d


def quantize_for_asset(val: Decimal | int | str, precision: int = 2) -> Decimal:
    """Quantizes a numeric value to exact asset decimal precision (2 for INR/USD, 8 for BTC)."""
    if precision < 0 or precision > 18:
        raise ValueError(f"Precision must be between 0 and 18, got {precision}")
    d = _ensure_finite_decimal(val, "quantize_for_asset")
    quantum = Decimal(1) if precision == 0 else Decimal(f"1e-{precision}")
    return d.quantize(quantum, rounding=ROUND_HALF_UP)


class DerivativePosition(BaseModel):
    """DTX / Derivatives position enforcing units * price * contract_multiplier == notional."""

    symbol: str
    units: Decimal = Field(..., gt=Decimal("0"))
    price: Decimal = Field(..., ge=Decimal("0"))
    contract_multiplier: Decimal = Field(..., gt=Decimal("0"))
    notional_value: Decimal = Field(..., ge=Decimal("0"))
    margin_blocked: Decimal = Field(..., ge=Decimal("0"))
    currency: str = Field(default="INR")

    @model_validator(mode="after")
    def validate_notional(self) -> "DerivativePosition":
        expected = quantize_for_asset(self.units * self.price * self.contract_multiplier, 2)
        claimed = quantize_for_asset(self.notional_value, 2)
        if abs(expected - claimed) > Decimal("0.01"):
            raise ValueError(f"Notional mismatch: expected {expected}, got {claimed}")
        return self


# ---------------------------------------------------------------------------
# Valve 1: Live FX & FX P&L (Realized vs Unrealized FX P&L)
# ---------------------------------------------------------------------------
class FXRateQuote(BaseModel):
    base_currency: str
    quote_currency: str
    spot_rate: Decimal = Field(..., gt=Decimal("0"))
    as_of_date: date


class FXValuation(BaseModel):
    realized_fx_pnl: Decimal
    unrealized_fx_pnl: Decimal
    base_currency: str


def compute_fx_pnl(
    quantity: Decimal,
    buy_price_local: Decimal,
    current_or_sell_price_local: Decimal,
    buy_fx_rate: Decimal,
    spot_or_sell_fx_rate: Decimal,
    is_realized: bool,
    base_currency: str = "INR",
) -> FXValuation:
    """Computes pure FX P&L isolated from local asset price movement."""
    qty = _ensure_finite_decimal(quantity, "quantity")
    buy_px = _ensure_finite_decimal(buy_price_local, "buy_price_local")
    _ensure_finite_decimal(current_or_sell_price_local, "current_or_sell_price_local")
    buy_fx = _ensure_finite_decimal(buy_fx_rate, "buy_fx_rate")
    new_fx = _ensure_finite_decimal(spot_or_sell_fx_rate, "spot_or_sell_fx_rate")
    if buy_fx <= Decimal("0") or new_fx <= Decimal("0"):
        raise ValueError("FX rates must be strictly positive")
    cost_at_buy_fx = qty * buy_px * buy_fx
    cost_at_new_fx = qty * buy_px * new_fx
    fx_delta = quantize_for_asset(cost_at_new_fx - cost_at_buy_fx, 2)
    if is_realized:
        return FXValuation(realized_fx_pnl=fx_delta, unrealized_fx_pnl=Decimal("0.00"), base_currency=base_currency)
    return FXValuation(realized_fx_pnl=Decimal("0.00"), unrealized_fx_pnl=fx_delta, base_currency=base_currency)


# ---------------------------------------------------------------------------
# Valve 2: Tax Lots (Atomic FIFO / STCG / LTCG)
# ---------------------------------------------------------------------------
class HoldingPeriodStatus(str, Enum):
    SHORT_TERM = "SHORT_TERM"
    LONG_TERM = "LONG_TERM"


_LONG_TERM_DAYS_BY_ASSET: Dict[str, int] = {
    "EQUITY": 365,
    "IND_STOCK": 365,
    "EQUITY_MF": 365,
    "MUTUAL_FUND": 365,
    "MUTUAL_FUND_EQUITY": 365,
    "US_STOCK": 730,
    "UNLISTED": 730,
    "UNLISTED_EQUITY": 730,
    "COMMODITY": 730,
    "GOLD": 730,
    "REAL_ESTATE": 730,
    "DEBT": 1095,
    "DEBT_MF": 1095,
    "MUTUAL_FUND_DEBT": 1095,
    "FIXED_DEPOSIT": 1095,
    "BOND": 1095,
    "BOND_UNLISTED": 1095,
}


def get_long_term_holding_days(asset_class: str | Enum) -> int:
    """Returns statutory LTCG holding-period threshold in days by asset class."""
    key = (asset_class.value if isinstance(asset_class, Enum) else str(asset_class)).strip().upper()
    if key not in _LONG_TERM_DAYS_BY_ASSET:
        raise ValueError(f"Unknown tax asset_class for LTCG holding period: {asset_class!r}")
    return _LONG_TERM_DAYS_BY_ASSET[key]


class TransactionChargesReport(BaseModel):
    """Deterministic breakdown of STT, brokerage, and exit load charges."""

    gross_value: Decimal
    stt: Decimal
    brokerage: Decimal
    exit_load: Decimal
    total_charges: Decimal
    net_proceeds: Decimal


def compute_transaction_charges(
    gross_value: Decimal | int | str,
    held_days: int = 0,
    stt_rate: Decimal = Decimal("0"),
    brokerage: Decimal = Decimal("0"),
    exit_load_rate: Decimal = Decimal("0"),
    exit_load_days: int = 365,
) -> TransactionChargesReport:
    """Computes deterministic STT, brokerage, and time-gated exit load charges."""
    gross = quantize_for_asset(gross_value, 2)
    if gross < Decimal("0"):
        raise ValueError(f"gross_value cannot be negative: {gross}")
    if held_days < 0:
        raise ValueError(f"held_days cannot be negative: {held_days}")
    if stt_rate < Decimal("0") or brokerage < Decimal("0") or exit_load_rate < Decimal("0"):
        raise ValueError("Transaction fee rates and brokerage must be non-negative")
    if exit_load_days < 0:
        raise ValueError("exit_load_days must be non-negative")

    stt_amt = quantize_for_asset(gross * stt_rate, 2)
    brokerage_amt = quantize_for_asset(brokerage, 2)
    exit_load_amt = (
        quantize_for_asset(gross * exit_load_rate, 2)
        if held_days < exit_load_days and exit_load_rate > Decimal("0")
        else Decimal("0.00")
    )
    total_charges = quantize_for_asset(stt_amt + brokerage_amt + exit_load_amt, 2)
    net_proceeds = quantize_for_asset(gross - total_charges, 2)
    return TransactionChargesReport(
        gross_value=gross,
        stt=stt_amt,
        brokerage=brokerage_amt,
        exit_load=exit_load_amt,
        total_charges=total_charges,
        net_proceeds=net_proceeds,
    )


class TaxLot(BaseModel):
    lot_id: str
    instrument_id: str
    open_date: date
    original_quantity: Decimal = Field(..., gt=Decimal("0"))
    remaining_quantity: Decimal = Field(..., ge=Decimal("0"))
    cost_basis_per_unit: Decimal = Field(..., ge=Decimal("0"))
    currency: str = Field(default="INR")
    precision: int = Field(default=2)
    asset_class: Optional[str] = None
    accumulated_dividend: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"))


class LotDisposalReceipt(BaseModel):
    lot_id: str
    quantity_sold: Decimal
    realized_pnl: Decimal
    holding_period_status: HoldingPeriodStatus
    gross_realized_pnl: Optional[Decimal] = None
    stt: Decimal = Decimal("0.00")
    brokerage: Decimal = Decimal("0.00")
    exit_load: Decimal = Decimal("0.00")
    total_charges: Decimal = Decimal("0.00")


def deplete_tax_lots_fifo(
    lots: List[TaxLot],
    sell_quantity: Decimal,
    sell_price_per_unit: Decimal,
    sell_date: date,
    long_term_days: Optional[int] = None,
    asset_class: Optional[str | Enum] = None,
    stt_rate: Decimal = Decimal("0"),
    brokerage: Decimal = Decimal("0"),
    exit_load_rate: Decimal = Decimal("0"),
    exit_load_days: int = 365,
) -> Tuple[List[TaxLot], List[LotDisposalReceipt]]:
    """Depletes open TaxLots strictly in FIFO (open_date ASC) order."""
    if sell_quantity <= Decimal("0"):
        raise ValueError("sell_quantity must be positive")
    if sell_price_per_unit < Decimal("0"):
        raise ValueError("sell_price_per_unit cannot be negative")
    total_available = sum((l.remaining_quantity for l in lots), Decimal("0"))
    if sell_quantity > total_available:
        raise ValueError(f"Insufficient tax lot quantity: requested {sell_quantity}, available {total_available}")

    if long_term_days is not None and long_term_days <= 0:
        raise ValueError("long_term_days must be positive")

    sorted_lots = sorted(lots, key=lambda l: (l.open_date, l.lot_id))
    remaining_to_sell = sell_quantity
    receipts: List[LotDisposalReceipt] = []
    updated_lots: List[TaxLot] = []
    total_brokerage = quantize_for_asset(brokerage, 2)
    allocated_brokerage = Decimal("0.00")

    for lot in sorted_lots:
        if remaining_to_sell <= Decimal("0") or lot.remaining_quantity <= Decimal("0"):
            updated_lots.append(lot)
            continue

        consume = min(lot.remaining_quantity, remaining_to_sell)
        gross_value = quantize_for_asset(sell_price_per_unit * consume, 2)
        gross_pnl = quantize_for_asset((sell_price_per_unit - lot.cost_basis_per_unit) * consume, 2)
        held_days = (sell_date - lot.open_date).days
        if held_days < 0:
            raise ValueError(f"sell_date {sell_date} precedes lot open_date {lot.open_date}")

        effective_asset = asset_class or lot.asset_class
        threshold_days = (
            long_term_days
            if long_term_days is not None
            else (get_long_term_holding_days(effective_asset) if effective_asset else 365)
        )
        status = HoldingPeriodStatus.LONG_TERM if held_days >= threshold_days else HoldingPeriodStatus.SHORT_TERM

        is_last_consumed = (remaining_to_sell - consume) <= Decimal("0")
        if total_brokerage > Decimal("0"):
            if is_last_consumed:
                lot_brokerage = quantize_for_asset(total_brokerage - allocated_brokerage, 2)
            else:
                lot_brokerage = quantize_for_asset((total_brokerage * consume) / sell_quantity, 2)
                allocated_brokerage += lot_brokerage
        else:
            lot_brokerage = Decimal("0.00")

        charges = compute_transaction_charges(
            gross_value=gross_value,
            held_days=held_days,
            stt_rate=stt_rate,
            brokerage=lot_brokerage,
            exit_load_rate=exit_load_rate,
            exit_load_days=exit_load_days,
        )
        net_pnl = quantize_for_asset(gross_pnl - charges.total_charges, 2)

        receipts.append(
            LotDisposalReceipt(
                lot_id=lot.lot_id,
                quantity_sold=quantize_for_asset(consume, lot.precision),
                realized_pnl=net_pnl,
                holding_period_status=status,
                gross_realized_pnl=gross_pnl,
                stt=charges.stt,
                brokerage=charges.brokerage,
                exit_load=charges.exit_load,
                total_charges=charges.total_charges,
            )
        )
        new_rem = quantize_for_asset(lot.remaining_quantity - consume, lot.precision)
        updated_lots.append(lot.model_copy(update={"remaining_quantity": new_rem}))
        remaining_to_sell -= consume

    return updated_lots, receipts


# ---------------------------------------------------------------------------
# Valve 3: T+1 Settlement State Machine (Double-Entry Journal)
# ---------------------------------------------------------------------------
class SettlementState(str, Enum):
    TRADE_DATE_T = "TRADE_DATE_T"
    PENDING_SETTLEMENT = "PENDING_SETTLEMENT"
    SETTLED_T_PLUS_1 = "SETTLED_T_PLUS_1"


class LedgerPosting(BaseModel):
    account_id: str
    direction: Literal["DEBIT", "CREDIT"]
    amount: Decimal = Field(..., gt=Decimal("0"))
    currency: str = Field(default="INR")


class SettlementJournal(BaseModel):
    journal_id: str
    trade_date: date
    settlement_date: date
    state: SettlementState
    postings: List[LedgerPosting] = Field(..., min_length=2)

    @model_validator(mode="after")
    def validate_double_entry(self) -> "SettlementJournal":
        debits = sum((p.amount for p in self.postings if p.direction == "DEBIT"), Decimal("0"))
        credits = sum((p.amount for p in self.postings if p.direction == "CREDIT"), Decimal("0"))
        if quantize_for_asset(debits, 2) != quantize_for_asset(credits, 2):
            raise ValueError(f"Double-Entry breach: Debits ({debits}) != Credits ({credits})")
        return self


def create_t_plus_1_journal(
    journal_id: str,
    trade_date: date,
    settlement_date: date,
    asset_account: str,
    amount: Decimal,
    currency: str = "INR",
) -> SettlementJournal:
    """Books Trade Date (T) entry: Dr. Asset / Cr. Due to Broker."""
    amt = quantize_for_asset(amount, 2)
    return SettlementJournal(
        journal_id=journal_id,
        trade_date=trade_date,
        settlement_date=settlement_date,
        state=SettlementState.TRADE_DATE_T,
        postings=[
            LedgerPosting(account_id=asset_account, direction="DEBIT", amount=amt, currency=currency),
            LedgerPosting(account_id="DUE_TO_BROKER_CLEARING", direction="CREDIT", amount=amt, currency=currency),
        ],
    )


def settle_journal_t_plus_1(journal: SettlementJournal, cash_account: str = "CUSTODIAN_CASH") -> SettlementJournal:
    """Transitions T -> T+1 settled state: Dr. Due to Broker / Cr. Custodian Cash."""
    if journal.state == SettlementState.SETTLED_T_PLUS_1:
        raise ValueError(f"Journal {journal.journal_id} is already settled")
    currencies = {p.currency.strip().upper() for p in journal.postings}
    if len(currencies) != 1:
        raise ValueError(f"Journal {journal.journal_id} has mixed currencies: {sorted(currencies)}")
    amt = quantize_for_asset(
        sum((p.amount for p in journal.postings if p.direction == "DEBIT"), Decimal("0")),
        2,
    )
    curr = next(iter(currencies))
    return SettlementJournal(
        journal_id=f"{journal.journal_id}-SETTLE",
        trade_date=journal.trade_date,
        settlement_date=journal.settlement_date,
        state=SettlementState.SETTLED_T_PLUS_1,
        postings=[
            LedgerPosting(account_id="DUE_TO_BROKER_CLEARING", direction="DEBIT", amount=amt, currency=curr),
            LedgerPosting(account_id=cash_account, direction="CREDIT", amount=amt, currency=curr),
        ],
    )


# ---------------------------------------------------------------------------
# Valve 5: Corporate Actions (SPLIT | BONUS | DIVIDEND | CRYPTO_FORK)
# ---------------------------------------------------------------------------
class CorporateActionType(str, Enum):
    SPLIT = "SPLIT"
    BONUS = "BONUS"
    DIVIDEND = "DIVIDEND"
    CRYPTO_FORK = "CRYPTO_FORK"


class DividendPayoutReceipt(BaseModel):
    """Deterministic cash dividend & TDS withholding receipt for a TaxLot."""

    lot_id: str
    instrument_id: str
    eligible_units: Decimal
    dividend_per_unit: Decimal
    gross_dividend: Decimal
    tds_withheld: Decimal
    net_dividend: Decimal


def compute_dividend_payout(
    lot: TaxLot,
    dividend_per_unit: Decimal | int | str,
    tds_rate: Decimal = Decimal("0.00"),
) -> DividendPayoutReceipt:
    """Computes deterministic gross dividend, TDS withholding, and net cash payout."""
    div_pu = quantize_for_asset(dividend_per_unit, 4)
    if div_pu <= Decimal("0"):
        raise ValueError("dividend_per_unit must be positive")
    if tds_rate < Decimal("0") or tds_rate > Decimal("1"):
        raise ValueError("tds_rate must be in [0, 1]")
    gross = quantize_for_asset(lot.remaining_quantity * div_pu, 2)
    tds = quantize_for_asset(gross * tds_rate, 2)
    net = quantize_for_asset(gross - tds, 2)
    return DividendPayoutReceipt(
        lot_id=lot.lot_id,
        instrument_id=lot.instrument_id,
        eligible_units=lot.remaining_quantity,
        dividend_per_unit=div_pu,
        gross_dividend=gross,
        tds_withheld=tds,
        net_dividend=net,
    )


def apply_corporate_action(
    lot: TaxLot,
    action_type: CorporateActionType,
    ratio: Decimal,
    reinvest_price: Optional[Decimal] = None,
) -> TaxLot:
    """Deterministically adjusts TaxLot units, cost basis, or accrued dividend."""
    if ratio <= Decimal("0"):
        raise ValueError("Corporate action ratio must be positive")
    if action_type in (CorporateActionType.SPLIT, CorporateActionType.BONUS):
        new_orig = quantize_for_asset(lot.original_quantity * ratio, lot.precision)
        new_rem = quantize_for_asset(lot.remaining_quantity * ratio, lot.precision)
        new_basis = quantize_for_asset(lot.cost_basis_per_unit / ratio, 4)
        return lot.model_copy(
            update={
                "original_quantity": new_orig,
                "remaining_quantity": new_rem,
                "cost_basis_per_unit": new_basis,
            }
        )
    if action_type == CorporateActionType.DIVIDEND:
        cash_payout = quantize_for_asset(lot.remaining_quantity * ratio, 2)
        new_acc_div = quantize_for_asset(lot.accumulated_dividend + cash_payout, 2)
        if reinvest_price is not None:
            if reinvest_price <= Decimal("0"):
                raise ValueError("reinvest_price must be positive for dividend reinvestment")
            added_units = quantize_for_asset(cash_payout / reinvest_price, lot.precision)
            new_rem = quantize_for_asset(lot.remaining_quantity + added_units, lot.precision)
            new_orig = quantize_for_asset(lot.original_quantity + added_units, lot.precision)
            total_cost = (lot.remaining_quantity * lot.cost_basis_per_unit) + cash_payout
            new_basis = (
                quantize_for_asset(total_cost / new_rem, 4)
                if new_rem > Decimal("0")
                else lot.cost_basis_per_unit
            )
            return lot.model_copy(
                update={
                    "original_quantity": new_orig,
                    "remaining_quantity": new_rem,
                    "cost_basis_per_unit": new_basis,
                    "accumulated_dividend": new_acc_div,
                }
            )
        return lot.model_copy(update={"accumulated_dividend": new_acc_div})
    return lot


# ---------------------------------------------------------------------------
# CP-4: Alphabet 10-K Style CFO Risk & Concentration Gates (100% Decimal)
# ---------------------------------------------------------------------------
class LiquidityTier(str, Enum):
    T_PLUS_1 = "T+1"
    T_PLUS_7 = "T+7"
    ILLIQUID = "ILLIQUID"


class CounterpartyCapReport(BaseModel):
    """Counterparty concentration report enforcing max single-counterparty cap."""

    total_exposure_inr: Decimal
    max_single_pct: Decimal
    counterparty_pcts: Dict[str, Decimal]
    breached_counterparties: List[str]
    cap_passed: bool


def evaluate_counterparty_caps(
    exposures_inr: Dict[str, Decimal],
    max_single_pct: Decimal = Decimal("40.00"),
) -> CounterpartyCapReport:
    """Evaluates counterparty concentration against a max single-entity percentage cap."""
    if not exposures_inr:
        raise ValueError("exposures_inr cannot be empty")
    max_pct = _ensure_finite_decimal(max_single_pct, "max_single_pct")
    if max_pct <= Decimal("0") or max_pct > Decimal("100"):
        raise ValueError("max_single_pct must be in (0, 100]")

    normalized_exposures: Dict[str, Decimal] = {}
    for cp, raw_amt in exposures_inr.items():
        cp_key = str(cp).strip().upper()
        if not cp_key:
            raise ValueError("Counterparty identifier cannot be empty")
        amt = _ensure_finite_decimal(raw_amt, f"exposure[{cp_key}]")
        if amt < Decimal("0"):
            raise ValueError(f"Negative exposure not allowed for counterparty {cp_key}: {amt}")
        normalized_exposures[cp_key] = quantize_for_asset(
            normalized_exposures.get(cp_key, Decimal("0.00")) + amt, 2
        )

    total = quantize_for_asset(sum(normalized_exposures.values(), Decimal("0")), 2)
    if total <= Decimal("0"):
        raise ValueError("Total counterparty exposure must be strictly positive")

    counterparty_pcts: Dict[str, Decimal] = {}
    breached_counterparties: List[str] = []
    for cp, amt in normalized_exposures.items():
        pct = quantize_for_asset((amt * Decimal("100")) / total, 2)
        counterparty_pcts[cp] = pct
        if pct > max_pct:
            breached_counterparties.append(cp)

    return CounterpartyCapReport(
        total_exposure_inr=total,
        max_single_pct=quantize_for_asset(max_pct, 2),
        counterparty_pcts=counterparty_pcts,
        breached_counterparties=breached_counterparties,
        cap_passed=len(breached_counterparties) == 0,
    )


class CurrencyExposureReport(BaseModel):
    """FX concentration report capping non-INR single-currency exposure."""

    total_portfolio_inr: Decimal
    max_single_fx_pct: Decimal
    currency_pcts: Dict[str, Decimal]
    breached_currencies: List[str]
    fx_cap_passed: bool


def evaluate_currency_exposure(
    currency_totals_inr: Dict[str, Decimal],
    max_single_fx_pct: Decimal = Decimal("60.00"),
) -> CurrencyExposureReport:
    """Evaluates currency breakdown and flags non-INR FX exposures above max_single_fx_pct."""
    if not currency_totals_inr:
        raise ValueError("currency_totals_inr cannot be empty")
    max_fx = _ensure_finite_decimal(max_single_fx_pct, "max_single_fx_pct")
    if max_fx <= Decimal("0") or max_fx > Decimal("100"):
        raise ValueError("max_single_fx_pct must be in (0, 100]")

    normalized_ccys: Dict[str, Decimal] = {}
    for ccy, raw_amt in currency_totals_inr.items():
        ccy_key = str(ccy).strip().upper()
        if not ccy_key:
            raise ValueError("Currency code cannot be empty")
        amt = _ensure_finite_decimal(raw_amt, f"currency[{ccy_key}]")
        if amt < Decimal("0"):
            raise ValueError(f"Negative exposure not allowed for currency {ccy_key}: {amt}")
        normalized_ccys[ccy_key] = quantize_for_asset(
            normalized_ccys.get(ccy_key, Decimal("0.00")) + amt, 2
        )

    total = quantize_for_asset(sum(normalized_ccys.values(), Decimal("0")), 2)
    if total <= Decimal("0"):
        raise ValueError("Total currency exposure must be strictly positive")

    currency_pcts: Dict[str, Decimal] = {}
    breached_currencies: List[str] = []
    for ccy, amt in normalized_ccys.items():
        pct = quantize_for_asset((amt * Decimal("100")) / total, 2)
        currency_pcts[ccy] = pct
        if ccy != "INR" and pct > max_fx:
            breached_currencies.append(ccy)

    return CurrencyExposureReport(
        total_portfolio_inr=total,
        max_single_fx_pct=quantize_for_asset(max_fx, 2),
        currency_pcts=currency_pcts,
        breached_currencies=breached_currencies,
        fx_cap_passed=len(breached_currencies) == 0,
    )


class LiquidityWaterfallReport(BaseModel):
    """Liquidity tier waterfall report enforcing minimum T+1 liquid cash buffer."""

    total_portfolio_inr: Decimal
    min_t1_pct: Decimal
    tier_totals_inr: Dict[LiquidityTier, Decimal]
    t1_pct: Decimal
    t7_pct: Decimal
    illiquid_pct: Decimal
    waterfall_passed: bool


def evaluate_liquidity_waterfall(
    tier_totals_inr: Dict[LiquidityTier, Decimal],
    min_t1_pct: Decimal = Decimal("10.00"),
) -> LiquidityWaterfallReport:
    """Evaluates T+1 / T+7 / ILLIQUID waterfall percentages against min_t1_pct floor."""
    if not tier_totals_inr:
        raise ValueError("tier_totals_inr cannot be empty")
    min_t1 = _ensure_finite_decimal(min_t1_pct, "min_t1_pct")
    if min_t1 < Decimal("0") or min_t1 > Decimal("100"):
        raise ValueError("min_t1_pct must be in [0, 100]")
    for tier, raw_amt in tier_totals_inr.items():
        amt = _ensure_finite_decimal(raw_amt, f"tier[{tier}]")
        if amt < Decimal("0"):
            raise ValueError(f"Negative exposure not allowed for tier {tier}: {amt}")

    t1_amt = quantize_for_asset(tier_totals_inr.get(LiquidityTier.T_PLUS_1, Decimal("0")), 2)
    t7_amt = quantize_for_asset(tier_totals_inr.get(LiquidityTier.T_PLUS_7, Decimal("0")), 2)
    illiquid_amt = quantize_for_asset(tier_totals_inr.get(LiquidityTier.ILLIQUID, Decimal("0")), 2)

    total = quantize_for_asset(t1_amt + t7_amt + illiquid_amt, 2)
    if total <= Decimal("0"):
        raise ValueError("Total liquidity waterfall exposure must be strictly positive")

    t1_pct = quantize_for_asset((t1_amt * Decimal("100")) / total, 2)
    t7_pct = quantize_for_asset((t7_amt * Decimal("100")) / total, 2)
    illiquid_pct = quantize_for_asset((illiquid_amt * Decimal("100")) / total, 2)

    return LiquidityWaterfallReport(
        total_portfolio_inr=total,
        min_t1_pct=quantize_for_asset(min_t1, 2),
        tier_totals_inr={
            LiquidityTier.T_PLUS_1: t1_amt,
            LiquidityTier.T_PLUS_7: t7_amt,
            LiquidityTier.ILLIQUID: illiquid_amt,
        },
        t1_pct=t1_pct,
        t7_pct=t7_pct,
        illiquid_pct=illiquid_pct,
        waterfall_passed=t1_pct >= min_t1,
    )


class PortfolioRiskGuardrailsReport(BaseModel):
    """Unified CIO risk guardrail report across concentration, counterparty, FX, and liquidity."""

    total_portfolio_inr: Decimal
    max_holding_pct: Decimal
    concentration_breaches: Dict[str, Decimal]
    counterparty_caps: CounterpartyCapReport
    currency_exposure: CurrencyExposureReport
    liquidity_waterfall: LiquidityWaterfallReport
    violations: List[str]
    passed: bool


_DEFAULT_LIQUID_KEYWORDS = ("LIQUID", "OVERNIGHT", "MONEY MARKET", "TREASURY")


def evaluate_portfolio_risk_guardrails(
    holdings: Sequence[Any],
    counterparty_map: Optional[Dict[str, str]] = None,
    max_holding_pct: Decimal = Decimal("30.00"),
    max_single_counterparty_pct: Decimal = Decimal("40.00"),
    max_single_fx_pct: Decimal = Decimal("60.00"),
    min_t1_pct: Decimal = Decimal("10.00"),
) -> PortfolioRiskGuardrailsReport:
    """Evaluates single-holding concentration, counterparty, FX, and liquidity valves."""
    if not holdings:
        raise ValueError("holdings cannot be empty")
    max_hold = _ensure_finite_decimal(max_holding_pct, "max_holding_pct")
    if max_hold <= Decimal("0") or max_hold > Decimal("100"):
        raise ValueError("max_holding_pct must be in (0, 100]")

    cp_map = {str(k).strip().upper(): str(v).strip().upper() for k, v in (counterparty_map or {}).items()}
    symbol_totals: Dict[str, Decimal] = {}
    exposures_inr: Dict[str, Decimal] = {}
    currency_totals_inr: Dict[str, Decimal] = {}
    tier_totals_inr: Dict[LiquidityTier, Decimal] = {
        LiquidityTier.T_PLUS_1: Decimal("0.00"),
        LiquidityTier.T_PLUS_7: Decimal("0.00"),
        LiquidityTier.ILLIQUID: Decimal("0.00"),
    }

    for h in holdings:
        ac_raw = _extract_holding_attr(h, "asset_class", "IND_STOCK")
        ac = (ac_raw.value if isinstance(ac_raw, Enum) else str(ac_raw)).strip().upper()
        if ac == "LIABILITY":
            continue
        sym = str(_extract_holding_attr(h, "symbol", "")).strip().upper()
        if not sym:
            raise ValueError("Holding missing symbol for risk guardrail evaluation")
        val = quantize_for_asset(_extract_holding_attr(h, "current_value", 0), 2)
        if val < Decimal("0"):
            raise ValueError(f"Negative current_value forbidden for {sym}: {val}")

        symbol_totals[sym] = quantize_for_asset(symbol_totals.get(sym, Decimal("0.00")) + val, 2)

        holding_id = str(_extract_holding_attr(h, "holding_id", "")).strip().upper()
        exchange = str(_extract_holding_attr(h, "exchange", "") or "").strip().upper()
        cp_key = cp_map.get(sym) or cp_map.get(holding_id) or exchange or ac
        exposures_inr[cp_key] = quantize_for_asset(exposures_inr.get(cp_key, Decimal("0.00")) + val, 2)

        ccy = str(_extract_holding_attr(h, "currency", "INR") or "INR").strip().upper()
        currency_totals_inr[ccy] = quantize_for_asset(
            currency_totals_inr.get(ccy, Decimal("0.00")) + val, 2
        )

        if ac == "CASH":
            tier = LiquidityTier.T_PLUS_1
        elif ac == "MUTUAL_FUND":
            name = str(_extract_holding_attr(h, "name", "") or "")
            sector = str(_extract_holding_attr(h, "sector", "") or "")
            desc = f"{sym} {name} {sector}".upper()
            tier = LiquidityTier.T_PLUS_1 if any(kw in desc for kw in _DEFAULT_LIQUID_KEYWORDS) else LiquidityTier.T_PLUS_7
        elif ac in ("IND_STOCK", "US_STOCK", "COMMODITY"):
            tier = LiquidityTier.T_PLUS_7
        else:
            tier = LiquidityTier.ILLIQUID
        tier_totals_inr[tier] = quantize_for_asset(tier_totals_inr[tier] + val, 2)

    total_inr = quantize_for_asset(sum(symbol_totals.values(), Decimal("0.00")), 2)
    if total_inr <= Decimal("0"):
        raise ValueError("Total non-liability portfolio value must be strictly positive")

    concentration_breaches: Dict[str, Decimal] = {}
    violations: List[str] = []
    for sym in sorted(symbol_totals):
        pct = quantize_for_asset((symbol_totals[sym] * Decimal("100")) / total_inr, 2)
        if pct > max_hold:
            concentration_breaches[sym] = pct
            violations.append(
                f"Single-holding concentration breach: {sym} at {pct}% > {quantize_for_asset(max_hold, 2)}%"
            )

    cp_report = evaluate_counterparty_caps(exposures_inr, max_single_pct=max_single_counterparty_pct)
    if not cp_report.cap_passed:
        for cp in cp_report.breached_counterparties:
            violations.append(
                f"Counterparty cap breach: {cp} at {cp_report.counterparty_pcts[cp]}% > {cp_report.max_single_pct}%"
            )

    fx_report = evaluate_currency_exposure(currency_totals_inr, max_single_fx_pct=max_single_fx_pct)
    if not fx_report.fx_cap_passed:
        for ccy in fx_report.breached_currencies:
            violations.append(
                f"FX exposure cap breach: {ccy} at {fx_report.currency_pcts[ccy]}% > {fx_report.max_single_fx_pct}%"
            )

    liq_report = evaluate_liquidity_waterfall(tier_totals_inr, min_t1_pct=min_t1_pct)
    if not liq_report.waterfall_passed:
        violations.append(
            f"Liquidity T+1 floor breach: {liq_report.t1_pct}% < {liq_report.min_t1_pct}%"
        )

    return PortfolioRiskGuardrailsReport(
        total_portfolio_inr=total_inr,
        max_holding_pct=quantize_for_asset(max_hold, 2),
        concentration_breaches=concentration_breaches,
        counterparty_caps=cp_report,
        currency_exposure=fx_report,
        liquidity_waterfall=liq_report,
        violations=violations,
        passed=len(violations) == 0,
    )


# ---------------------------------------------------------------------------
# CP-5: Rebalancing & Drift Engine + XIRR / Peak-to-Trough Max Drawdown
# ---------------------------------------------------------------------------
class RebalanceOrder(BaseModel):
    """Deterministic buy/sell rebalance order emitted when drift exceeds drift_band_pct."""

    instrument: str
    action: Literal["BUY", "SELL"]
    current_value_inr: Decimal
    target_value_inr: Decimal
    order_amount_inr: Decimal = Field(..., gt=Decimal("0"))
    current_weight_pct: Decimal
    target_weight_pct: Decimal
    drift_pct: Decimal
    estimated_units: Optional[Decimal] = None


class RebalancePlan(BaseModel):
    """Deterministic portfolio drift analysis and rebalance order plan."""

    total_portfolio_inr: Decimal
    drift_band_pct: Decimal
    rebalance_required: bool
    orders: List[RebalanceOrder]
    weights: Dict[str, Dict[str, Decimal]]


def _extract_holding_attr(item: Any, attr: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(attr, default)
    return getattr(item, attr, default)


def compute_rebalance_plan(
    holdings: Sequence[Any] | Dict[str, Decimal | int | str],
    target_weights: Dict[str, Decimal | int | str],
    drift_band_pct: Decimal = Decimal("5.00"),
) -> RebalancePlan:
    """Computes deterministic BUY/SELL orders when bucket weights breach drift_band_pct."""
    if not target_weights:
        raise ValueError("target_weights cannot be empty")
    if drift_band_pct < Decimal("0") or drift_band_pct > Decimal("100"):
        raise ValueError("drift_band_pct must be in [0, 100]")

    parsed_targets: Dict[str, Decimal] = {}
    for key, wt in target_weights.items():
        w_dec = quantize_for_asset(wt, 2)
        if w_dec < Decimal("0") or w_dec > Decimal("100"):
            raise ValueError(f"Invalid target weight for {key}: {w_dec}")
        parsed_targets[str(key)] = w_dec

    weight_sum = sum(parsed_targets.values(), Decimal("0.00"))
    if weight_sum != Decimal("100.00"):
        raise ValueError(f"target_weights must sum to exactly 100.00%, got {weight_sum}%")

    bucket_values: Dict[str, Decimal] = {k: Decimal("0.00") for k in parsed_targets}
    unit_prices: Dict[str, Decimal] = {}

    if isinstance(holdings, dict):
        if not holdings:
            raise ValueError("holdings cannot be empty")
        for key, val in holdings.items():
            amt = quantize_for_asset(val, 2)
            if amt < Decimal("0"):
                raise ValueError(f"Negative holding value not allowed for {key}: {amt}")
            k_str = str(key)
            bucket_values[k_str] = quantize_for_asset(
                bucket_values.get(k_str, Decimal("0.00")) + amt, 2
            )
    else:
        if not holdings:
            raise ValueError("holdings cannot be empty")
        # Determine whether target_weights keys represent asset classes or symbols
        sample_classes = set()
        for h in holdings:
            ac = _extract_holding_attr(h, "asset_class")
            if ac is not None:
                sample_classes.add(ac.value if isinstance(ac, Enum) else str(ac))
        group_by_asset_class = bool(sample_classes) and all(
            k in sample_classes for k in parsed_targets
        )

        for h in holdings:
            val = quantize_for_asset(_extract_holding_attr(h, "current_value", 0), 2)
            if val < Decimal("0"):
                raise ValueError(f"Negative holding value not allowed: {val}")
            ac = _extract_holding_attr(h, "asset_class")
            ac_str = (ac.value if isinstance(ac, Enum) else str(ac)) if ac is not None else ""
            sym = str(_extract_holding_attr(h, "symbol", ""))
            bucket_key = ac_str if group_by_asset_class else sym
            if not bucket_key:
                raise ValueError("Holding missing symbol/asset_class for rebalancing")
            bucket_values[bucket_key] = quantize_for_asset(
                bucket_values.get(bucket_key, Decimal("0.00")) + val, 2
            )
            if not group_by_asset_class:
                price_raw = _extract_holding_attr(h, "current_price")
                if price_raw is not None:
                    p_dec = quantize_for_asset(price_raw, 2)
                    if p_dec > Decimal("0"):
                        unit_prices[bucket_key] = p_dec

    total_val = quantize_for_asset(sum(bucket_values.values(), Decimal("0.00")), 2)
    if total_val <= Decimal("0.00"):
        raise ValueError("Total portfolio value must be strictly positive for rebalancing")

    orders: List[RebalanceOrder] = []
    weights_summary: Dict[str, Dict[str, Decimal]] = {}
    all_keys = sorted(set(bucket_values.keys()) | set(parsed_targets.keys()))

    for key in all_keys:
        curr_val = quantize_for_asset(bucket_values.get(key, Decimal("0.00")), 2)
        target_wt = parsed_targets.get(key, Decimal("0.00"))
        curr_wt = quantize_for_asset((curr_val * Decimal("100")) / total_val, 2)
        drift = quantize_for_asset(curr_wt - target_wt, 2)
        target_val = quantize_for_asset((total_val * target_wt) / Decimal("100"), 2)
        delta = quantize_for_asset(target_val - curr_val, 2)

        weights_summary[key] = {
            "current_weight_pct": curr_wt,
            "target_weight_pct": target_wt,
            "drift_pct": drift,
        }

        breached = (abs(drift) > drift_band_pct) if drift_band_pct > Decimal("0") else (delta != Decimal("0.00"))
        if breached and abs(delta) >= Decimal("0.01"):
            action: Literal["BUY", "SELL"] = "BUY" if delta > Decimal("0") else "SELL"
            order_amt = quantize_for_asset(abs(delta), 2)
            est_units: Optional[Decimal] = None
            if key in unit_prices and unit_prices[key] > Decimal("0"):
                est_units = quantize_for_asset(order_amt / unit_prices[key], 3)
            orders.append(
                RebalanceOrder(
                    instrument=key,
                    action=action,
                    current_value_inr=curr_val,
                    target_value_inr=target_val,
                    order_amount_inr=order_amt,
                    current_weight_pct=curr_wt,
                    target_weight_pct=target_wt,
                    drift_pct=drift,
                    estimated_units=est_units,
                )
            )

    # Deterministic cash-first order: SELLs before BUYs, then alphabetical by instrument
    orders.sort(key=lambda o: (0 if o.action == "SELL" else 1, o.instrument))
    return RebalancePlan(
        total_portfolio_inr=total_val,
        drift_band_pct=quantize_for_asset(drift_band_pct, 2),
        rebalance_required=len(orders) > 0,
        orders=orders,
        weights=weights_summary,
    )


def compute_max_drawdown_pct(nav_series: Sequence[Decimal | int | str]) -> Decimal:
    """Computes peak-to-trough maximum drawdown percentage using pure Decimal math."""
    if not nav_series:
        raise ValueError("nav_series cannot be empty")
    parsed: List[Decimal] = []
    for item in nav_series:
        if isinstance(item, bool):
            raise ValueError("Boolean value forbidden in nav_series")
        try:
            d = item if isinstance(item, Decimal) else Decimal(str(item))
        except InvalidOperation as exc:
            raise ValueError(f"Invalid NAV value: {item!r}") from exc
        if not d.is_finite() or d <= Decimal("0"):
            raise ValueError(f"NAV values must be finite and strictly positive, got {d}")
        parsed.append(d)

    peak = parsed[0]
    max_dd = Decimal("0.00")
    for nav in parsed:
        if nav > peak:
            peak = nav
        dd = ((peak - nav) / peak) * Decimal("100")
        if dd > max_dd:
            max_dd = dd
    return quantize_for_asset(max_dd, 2)


def compute_xirr(
    cashflows: Sequence[Tuple[date, Decimal | int | str]],
    as_percentage: bool = False,
) -> Decimal:
    """Computes deterministic annualized XIRR via pure Decimal bisection (zero floats)."""
    if len(cashflows) < 2:
        raise ValueError("XIRR requires at least 2 cashflows")

    parsed: List[Tuple[date, Decimal]] = []
    has_pos = False
    has_neg = False
    for cf_date, amt in cashflows:
        if isinstance(amt, bool):
            raise ValueError("Boolean cashflow forbidden")
        try:
            d_amt = amt if isinstance(amt, Decimal) else Decimal(str(amt))
        except InvalidOperation as exc:
            raise ValueError(f"Invalid cashflow amount: {amt!r}") from exc
        if not d_amt.is_finite():
            raise ValueError(f"Non-finite cashflow forbidden: {amt!r}")
        if d_amt > Decimal("0"):
            has_pos = True
        elif d_amt < Decimal("0"):
            has_neg = True
        parsed.append((cf_date, d_amt))

    if not (has_pos and has_neg):
        raise ValueError("XIRR requires at least one negative and one positive cashflow")

    parsed.sort(key=lambda item: item[0])
    d0 = parsed[0][0]
    total_days = (parsed[-1][0] - d0).days
    if total_days <= 0:
        raise ValueError("XIRR requires cashflows spanning at least 1 day")

    year_days = Decimal("365")
    offsets = [Decimal((d - d0).days) / year_days for d, _ in parsed]
    amounts = [amt for _, amt in parsed]

    def _npv(rate: Decimal) -> Decimal:
        base = Decimal("1") + rate
        if base <= Decimal("0"):
            raise ValueError("Rate <= -1 is undefined for XIRR")
        total = Decimal("0")
        for amt, t in zip(amounts, offsets):
            total += amt / (base ** t)
        return total

    with localcontext() as ctx:
        ctx.prec = 80
        grid = [
            Decimal("-0.9999"),
            Decimal("-0.99"),
            Decimal("-0.9"),
            Decimal("-0.5"),
            Decimal("-0.2"),
            Decimal("0"),
            Decimal("0.1"),
            Decimal("0.25"),
            Decimal("0.5"),
            Decimal("1"),
            Decimal("2"),
            Decimal("5"),
            Decimal("10"),
            Decimal("50"),
            Decimal("100"),
            Decimal("1000"),
        ]

        bracket: Optional[Tuple[Decimal, Decimal]] = None
        prev_r = grid[0]
        prev_v = _npv(prev_r)
        if prev_v == Decimal("0"):
            rate_out = prev_r
            return quantize_for_asset(rate_out * Decimal("100") if as_percentage else rate_out, 4)

        for curr_r in grid[1:]:
            curr_v = _npv(curr_r)
            if curr_v == Decimal("0"):
                rate_out = curr_r
                return quantize_for_asset(
                    rate_out * Decimal("100") if as_percentage else rate_out, 4
                )
            if (prev_v > Decimal("0") and curr_v < Decimal("0")) or (
                prev_v < Decimal("0") and curr_v > Decimal("0")
            ):
                bracket = (prev_r, curr_r)
                break
            prev_r, prev_v = curr_r, curr_v

        # Adaptive expansion if not bracketed by default grid:
        if bracket is None:
            # 1. Expand upwards if signs haven't crossed (hyper-growth asset)
            hi = grid[-1]
            v_hi = _npv(hi)
            for _ in range(60):
                next_hi = hi * Decimal("10")
                v_next = _npv(next_hi)
                if (v_hi > Decimal("0") and v_next <= Decimal("0")) or (
                    v_hi < Decimal("0") and v_next >= Decimal("0")
                ):
                    bracket = (hi, next_hi)
                    break
                hi, v_hi = next_hi, v_next

        if bracket is None:
            # 2. Expand downwards towards -1 if still not bracketed (hyper-distressed asset)
            lo = grid[0]
            v_lo = _npv(lo)
            for _ in range(80):
                dist = Decimal("1") + lo
                next_lo = Decimal("-1") + dist / Decimal("10")
                if next_lo <= Decimal("-1"):
                    break
                v_next = _npv(next_lo)
                if (v_lo > Decimal("0") and v_next <= Decimal("0")) or (
                    v_lo < Decimal("0") and v_next >= Decimal("0")
                ):
                    bracket = (next_lo, lo)
                    break
                lo, v_lo = next_lo, v_next

        if bracket is None:
            raise ValueError("Unable to bracket XIRR root across adaptive search space")

        lo, hi = bracket
        v_lo = _npv(lo)
        mid = (lo + hi) / Decimal("2")
        for _ in range(200):
            mid = (lo + hi) / Decimal("2")
            v_mid = _npv(mid)
            if abs(v_mid) <= Decimal("1e-18") or abs(hi - lo) <= Decimal("1e-25"):
                break
            if (v_lo > Decimal("0") and v_mid > Decimal("0")) or (
                v_lo < Decimal("0") and v_mid < Decimal("0")
            ):
                lo = mid
                v_lo = v_mid
            else:
                hi = mid

        return quantize_for_asset(mid * Decimal("100") if as_percentage else mid, 4)
