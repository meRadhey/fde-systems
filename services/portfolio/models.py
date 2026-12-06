# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Canonical Pydantic V2 Schemas for IndMoney Portfolio & Wealth Engine."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field, field_validator, model_validator

from services.portfolio.cio_valves import quantize_for_asset


def quantize_money(val: Decimal | int | str) -> Decimal:
    """Sanitizes value to exact 2-decimal rupee precision."""
    return quantize_for_asset(val, 2)


def _parse_exact_decimal(v: Any) -> Decimal:
    """Converts Decimal, int, or numeric str into finite Decimal; rejects float/bool."""
    if isinstance(v, Decimal):
        d = v
    elif isinstance(v, bool) or not isinstance(v, (int, str)):
        raise TypeError(
            f"Exact Decimal, int, or str required (float forbidden); got {type(v).__name__}"
        )
    else:
        try:
            d = Decimal(str(v).strip())
        except InvalidOperation as exc:
            raise ValueError(f"Invalid Decimal value: {v!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Non-finite Decimal value forbidden: {v!r}")
    return d


class AssetClass(str, Enum):
    IND_STOCK = "IND_STOCK"
    MUTUAL_FUND = "MUTUAL_FUND"
    US_STOCK = "US_STOCK"
    EPF = "EPF"
    NPS = "NPS"
    FIXED_DEPOSIT = "FIXED_DEPOSIT"
    COMMODITY = "COMMODITY"
    CASH = "CASH"
    LIABILITY = "LIABILITY"


class HoldingItem(BaseModel):
    holding_id: str = Field(..., min_length=1)
    symbol: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    asset_class: AssetClass
    units: Decimal = Field(..., gt=Decimal("0.000"))
    avg_price: Decimal = Field(..., gt=Decimal("0.00"))
    current_price: Decimal = Field(..., ge=Decimal("0.00"))
    invested_value: Decimal = Field(..., ge=Decimal("0.00"))
    current_value: Decimal = Field(..., ge=Decimal("0.00"))
    unrealized_pnl: Decimal = Field(...)
    unrealized_pnl_pct: Decimal = Field(...)
    day_change: Decimal = Field(default=Decimal("0.00"))
    day_change_pct: Decimal = Field(default=Decimal("0.00"))
    currency: str = Field(default="INR")
    exchange: Optional[str] = None
    sector: Optional[str] = None

    @field_validator("units", "avg_price", "current_price", "invested_value", "current_value", "unrealized_pnl", "unrealized_pnl_pct", "day_change", "day_change_pct", mode="before")
    @classmethod
    def parse_decimals(cls, v):
        return _parse_exact_decimal(v)

    @model_validator(mode="after")
    def validate_math_invariants(self) -> "HoldingItem":
        # 1. Invested Value parity: units * avg_price
        calc_invested = quantize_money(self.units * self.avg_price)
        claimed_invested = quantize_money(self.invested_value)
        if abs(calc_invested - claimed_invested) > Decimal("0.05"):
            raise ValueError(
                f"Holding math mismatch on invested_value for {self.symbol}: "
                f"calc({self.units} * {self.avg_price} = {calc_invested}) != claimed({claimed_invested})"
            )

        # 2. Current Value parity: units * current_price
        calc_current = quantize_money(self.units * self.current_price)
        claimed_current = quantize_money(self.current_value)
        if abs(calc_current - claimed_current) > Decimal("0.05"):
            raise ValueError(
                f"Holding math mismatch on current_value for {self.symbol}: "
                f"calc({self.units} * {self.current_price} = {calc_current}) != claimed({claimed_current})"
            )

        # 3. Unrealized PnL parity: current_value - invested_value
        calc_pnl = quantize_money(claimed_current - claimed_invested)
        claimed_pnl = quantize_money(self.unrealized_pnl)
        if abs(calc_pnl - claimed_pnl) > Decimal("0.05"):
            raise ValueError(
                f"Holding math mismatch on unrealized_pnl for {self.symbol}: "
                f"calc({claimed_current} - {claimed_invested} = {calc_pnl}) != claimed({claimed_pnl})"
            )

        return self


class AssetAllocation(BaseModel):
    asset_class: AssetClass
    total_current_value: Decimal = Field(..., ge=Decimal("0.00"))
    total_invested_value: Decimal = Field(..., ge=Decimal("0.00"))
    total_unrealized_pnl: Decimal = Field(...)
    percentage_of_networth: Decimal = Field(..., ge=Decimal("0.00"), le=Decimal("100.00"))
    holding_count: int = Field(..., ge=1)

    @field_validator("total_current_value", "total_invested_value", "total_unrealized_pnl", "percentage_of_networth", mode="before")
    @classmethod
    def parse_decimals(cls, v):
        return _parse_exact_decimal(v)


class PortfolioSnapshot(BaseModel):
    snapshot_id: str = Field(..., min_length=1)
    account_id: str = Field(..., min_length=1)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    total_assets_value: Decimal = Field(..., ge=Decimal("0.00"))
    total_liabilities_value: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"))
    total_networth: Decimal = Field(...)
    total_invested: Decimal = Field(..., ge=Decimal("0.00"))
    total_unrealized_pnl: Decimal = Field(...)
    total_unrealized_pnl_pct: Decimal = Field(...)
    day_pnl: Decimal = Field(default=Decimal("0.00"))
    holdings: List[HoldingItem] = Field(..., min_length=1)
    allocations: List[AssetAllocation] = Field(..., min_length=1)

    @field_validator("total_assets_value", "total_liabilities_value", "total_networth", "total_invested", "total_unrealized_pnl", "total_unrealized_pnl_pct", "day_pnl", mode="before")
    @classmethod
    def parse_decimals(cls, v):
        return _parse_exact_decimal(v)

    @model_validator(mode="after")
    def validate_snapshot_invariants(self) -> "PortfolioSnapshot":
        # 1. Total assets equals sum of holding current values
        sum_holdings = sum(h.current_value for h in self.holdings)
        claimed_assets = quantize_money(self.total_assets_value)
        if abs(sum_holdings - claimed_assets) > Decimal("0.10"):
            raise ValueError(
                f"Portfolio total_assets_value mismatch: sum({sum_holdings}) != claimed({claimed_assets})"
            )

        # 2. Total Networth = Total Assets - Total Liabilities
        calc_networth = quantize_money(claimed_assets - self.total_liabilities_value)
        claimed_networth = quantize_money(self.total_networth)
        if abs(calc_networth - claimed_networth) > Decimal("0.05"):
            raise ValueError(
                f"Portfolio networth mismatch: calc({calc_networth}) != claimed({claimed_networth})"
            )

        # 3. Allocations sum to ~100%
        pct_sum = sum(a.percentage_of_networth for a in self.allocations)
        if abs(pct_sum - Decimal("100.00")) > Decimal("0.20"):
            raise ValueError(
                f"Asset allocations do not sum to 100%: sum is {pct_sum}%"
            )

        return self


class ValuationMetrics(BaseModel):
    account_id: str
    total_networth: Decimal
    total_invested: Decimal
    total_unrealized_pnl: Decimal
    total_unrealized_pnl_pct: Decimal
    top_performer: Optional[str] = None
    worst_performer: Optional[str] = None
    largest_holding: Optional[str] = None
    largest_holding_pct: Decimal = Decimal("0.00")
    equity_debt_ratio: str = "0:0"
    computed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator(
        "total_networth",
        "total_invested",
        "total_unrealized_pnl",
        "total_unrealized_pnl_pct",
        "largest_holding_pct",
        mode="before",
    )
    @classmethod
    def parse_decimals(cls, v):
        return _parse_exact_decimal(v)
