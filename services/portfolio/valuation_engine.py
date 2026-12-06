# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Canonical Pure Valuation Engine for IndMoney Wealth Sync."""

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from services.portfolio.models import (
    AssetAllocation,
    AssetClass,
    HoldingItem,
    PortfolioSnapshot,
    ValuationMetrics,
    quantize_money,
)

_DEBT_MF_KEYWORDS = (
    "DEBT",
    "LIQUID",
    "OVERNIGHT",
    "MONEY MARKET",
    "GILT",
    "BOND",
    "TREASURY",
    "DURATION",
    "FLOATER",
    "CREDIT RISK",
    "BANKING & PSU",
    "BANKING AND PSU",
    "FIXED INCOME",
    "TARGET MATURITY",
    "ARBITRAGE",
)
_COMMODITY_MF_KEYWORDS = ("GOLD", "SILVER", "COMMODITY")
_HYBRID_MF_KEYWORDS = (
    "HYBRID",
    "BALANCED",
    "MULTI ASSET",
    "EQUITY SAVINGS",
    "DYNAMIC ASSET",
)


class AssetBreakdown(BaseModel):
    """Granular multi-asset breakdown including Equity, Debt, Commodity, Cash, and Liability."""

    equity_value: Decimal
    debt_value: Decimal
    commodity_value: Decimal
    cash_value: Decimal
    liability_value: Decimal
    total_gross_assets: Decimal
    pct_breakdown: Dict[str, Decimal]


def classify_holding_bucket(
    holding: HoldingItem,
    sub_category: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Decimal]:
    """Classifies a holding into fractional weights across equity/debt/commodity/cash/liability."""
    if holding.asset_class in (AssetClass.IND_STOCK, AssetClass.US_STOCK):
        return {"equity": Decimal("1.00")}
    if holding.asset_class in (AssetClass.EPF, AssetClass.NPS, AssetClass.FIXED_DEPOSIT):
        return {"debt": Decimal("1.00")}
    if holding.asset_class == AssetClass.COMMODITY:
        return {"commodity": Decimal("1.00")}
    if holding.asset_class == AssetClass.CASH:
        return {"cash": Decimal("1.00")}
    if holding.asset_class == AssetClass.LIABILITY:
        return {"liability": Decimal("1.00")}

    # MUTUAL_FUND classification via sub_category / metadata / symbol / name / sector
    meta_parts: List[str] = []
    if sub_category:
        meta_parts.append(str(sub_category))
    if metadata:
        for key in ("sub_category", "category", "fund_category", "asset_sub_class"):
            val = metadata.get(key)
            if val:
                meta_parts.append(str(val))
    extra_sub = getattr(holding, "sub_category", None)
    if extra_sub:
        meta_parts.append(str(extra_sub))

    descriptor = " ".join(
        [holding.symbol, holding.name, holding.sector or "", *meta_parts]
    ).upper()

    if any(kw in descriptor for kw in _COMMODITY_MF_KEYWORDS):
        return {"commodity": Decimal("1.00")}
    if "CONSERVATIVE HYBRID" in descriptor or "DEBT HYBRID" in descriptor:
        return {"equity": Decimal("0.25"), "debt": Decimal("0.75")}
    if "AGGRESSIVE HYBRID" in descriptor:
        return {"equity": Decimal("0.75"), "debt": Decimal("0.25")}
    if any(kw in descriptor for kw in _HYBRID_MF_KEYWORDS):
        return {"equity": Decimal("0.50"), "debt": Decimal("0.50")}
    if any(kw in descriptor for kw in _DEBT_MF_KEYWORDS):
        return {"debt": Decimal("1.00")}
    return {"equity": Decimal("1.00")}


def compute_asset_breakdown(
    holdings: List[HoldingItem],
    metadata_by_holding: Optional[Dict[str, Dict[str, Any]]] = None,
) -> AssetBreakdown:
    """Computes exact asset-class exposure across equity, debt, commodity, cash, and liability."""
    if not holdings:
        raise ValueError("Cannot compute asset breakdown from empty holdings list.")

    buckets: Dict[str, Decimal] = {
        "equity": Decimal("0.00"),
        "debt": Decimal("0.00"),
        "commodity": Decimal("0.00"),
        "cash": Decimal("0.00"),
        "liability": Decimal("0.00"),
    }
    meta_map = metadata_by_holding or {}
    for h in holdings:
        meta = meta_map.get(h.holding_id) or meta_map.get(h.symbol)
        weights = classify_holding_bucket(h, metadata=meta)
        for bucket, weight in weights.items():
            buckets[bucket] += h.current_value * weight

    equity_val = quantize_money(buckets["equity"])
    debt_val = quantize_money(buckets["debt"])
    commodity_val = quantize_money(buckets["commodity"])
    cash_val = quantize_money(buckets["cash"])
    liability_val = quantize_money(buckets["liability"])
    total_gross = quantize_money(equity_val + debt_val + commodity_val + cash_val)

    pct_breakdown: Dict[str, Decimal] = {
        "equity": Decimal("0.00"),
        "debt": Decimal("0.00"),
        "commodity": Decimal("0.00"),
        "cash": Decimal("0.00"),
    }
    if total_gross > Decimal("0.00"):
        asset_vals = {
            "equity": equity_val,
            "debt": debt_val,
            "commodity": commodity_val,
            "cash": cash_val,
        }
        for key, val in asset_vals.items():
            pct_breakdown[key] = quantize_money((val / total_gross) * Decimal("100.00"))
        diff = Decimal("100.00") - sum(pct_breakdown.values())
        if abs(diff) <= Decimal("0.05"):
            largest_key = max(asset_vals.keys(), key=lambda k: asset_vals[k])
            pct_breakdown[largest_key] = quantize_money(pct_breakdown[largest_key] + diff)

    return AssetBreakdown(
        equity_value=equity_val,
        debt_value=debt_val,
        commodity_value=commodity_val,
        cash_value=cash_val,
        liability_value=liability_val,
        total_gross_assets=total_gross,
        pct_breakdown=pct_breakdown,
    )


def compute_allocations(
    holdings: List[HoldingItem],
    total_networth: Decimal,
) -> List[AssetAllocation]:
    """Calculates asset-class allocation breakdown with exact mathematical precision."""
    if total_networth <= Decimal("0.00"):
        raise ValueError("Total networth must be strictly greater than zero for allocation computation.")

    class_totals: Dict[AssetClass, Dict[str, Any]] = defaultdict(
        lambda: {"current": Decimal("0.00"), "invested": Decimal("0.00"), "count": 0}
    )

    for h in holdings:
        entry = class_totals[h.asset_class]
        entry["current"] += h.current_value
        entry["invested"] += h.invested_value
        entry["count"] += 1

    allocations: List[AssetAllocation] = []
    # Sort asset classes deterministically by name
    for asset_cls in sorted(class_totals.keys(), key=lambda x: x.value):
        data = class_totals[asset_cls]
        curr = quantize_money(data["current"])
        inv = quantize_money(data["invested"])
        pnl = quantize_money(curr - inv)
        pct = quantize_money((curr / total_networth) * Decimal("100.00"))

        allocations.append(
            AssetAllocation(
                asset_class=asset_cls,
                total_current_value=curr,
                total_invested_value=inv,
                total_unrealized_pnl=pnl,
                percentage_of_networth=pct,
                holding_count=data["count"],
            )
        )

    # Normalize last percentage if slight rounding offset occurs
    total_pct = sum(a.percentage_of_networth for a in allocations)
    diff = Decimal("100.00") - total_pct
    if abs(diff) <= Decimal("0.05") and allocations:
        # Adjust largest allocation to keep exact 100.00%
        largest = max(allocations, key=lambda a: a.total_current_value)
        idx = allocations.index(largest)
        allocations[idx] = AssetAllocation(
            asset_class=largest.asset_class,
            total_current_value=largest.total_current_value,
            total_invested_value=largest.total_invested_value,
            total_unrealized_pnl=largest.total_unrealized_pnl,
            percentage_of_networth=quantize_money(largest.percentage_of_networth + diff),
            holding_count=largest.holding_count,
        )

    return allocations


def revalue_portfolio(
    holdings: List[HoldingItem],
    price_feed: Dict[str, Decimal | int | str],
) -> List[HoldingItem]:
    """Revalues holdings with live price/NAV feed, enforcing mathematical consistency."""
    updated: List[HoldingItem] = []
    for h in holdings:
        symbol = h.symbol
        new_price = h.current_price
        if symbol in price_feed:
            new_price = quantize_money(price_feed[symbol])
            if new_price < Decimal("0.00"):
                raise ValueError(f"Negative price received for {symbol}: {new_price}")

        calc_current = quantize_money(h.units * new_price)
        calc_invested = quantize_money(h.units * h.avg_price)
        calc_pnl = quantize_money(calc_current - calc_invested)
        calc_pnl_pct = (
            quantize_money((calc_pnl / calc_invested) * Decimal("100.00"))
            if calc_invested > Decimal("0.00")
            else Decimal("0.00")
        )

        # Day change relative to previous current price
        old_current = h.current_value
        day_diff = quantize_money(calc_current - old_current)
        day_pct = (
            quantize_money((day_diff / old_current) * Decimal("100.00"))
            if old_current > Decimal("0.00")
            else Decimal("0.00")
        )

        updated.append(
            HoldingItem(
                holding_id=h.holding_id,
                symbol=h.symbol,
                name=h.name,
                asset_class=h.asset_class,
                units=h.units,
                avg_price=h.avg_price,
                current_price=new_price,
                invested_value=calc_invested,
                current_value=calc_current,
                unrealized_pnl=calc_pnl,
                unrealized_pnl_pct=calc_pnl_pct,
                day_change=day_diff,
                day_change_pct=day_pct,
                currency=h.currency,
                exchange=h.exchange,
                sector=h.sector,
            )
        )
    return updated


def build_portfolio_snapshot(
    account_id: str,
    snapshot_id: str,
    holdings: List[HoldingItem],
    liabilities: Decimal = Decimal("0.00"),
    timestamp: Optional[datetime] = None,
) -> PortfolioSnapshot:
    """Constructs a deterministic, fully-validated PortfolioSnapshot."""
    if not holdings:
        raise ValueError("Cannot build portfolio snapshot from empty holdings list.")

    total_assets = quantize_money(sum(h.current_value for h in holdings))
    total_invested = quantize_money(sum(h.invested_value for h in holdings))
    total_liabilities = quantize_money(liabilities)
    total_networth = quantize_money(total_assets - total_liabilities)
    total_pnl = quantize_money(total_assets - total_invested)
    total_pnl_pct = (
        quantize_money((total_pnl / total_invested) * Decimal("100.00"))
        if total_invested > Decimal("0.00")
        else Decimal("0.00")
    )
    day_pnl = quantize_money(sum(h.day_change for h in holdings))

    allocations = compute_allocations(holdings, total_networth)

    return PortfolioSnapshot(
        snapshot_id=snapshot_id,
        account_id=account_id,
        timestamp=timestamp or datetime.now(timezone.utc),
        total_assets_value=total_assets,
        total_liabilities_value=total_liabilities,
        total_networth=total_networth,
        total_invested=total_invested,
        total_unrealized_pnl=total_pnl,
        total_unrealized_pnl_pct=total_pnl_pct,
        day_pnl=day_pnl,
        holdings=holdings,
        allocations=allocations,
    )


def evaluate_portfolio_metrics(snapshot: PortfolioSnapshot) -> ValuationMetrics:
    """Calculates risk, concentration, and performance metrics across the portfolio."""
    if not snapshot.holdings:
        raise ValueError("Snapshot contains no holdings.")

    sorted_by_pnl = sorted(snapshot.holdings, key=lambda h: h.unrealized_pnl_pct)
    worst = sorted_by_pnl[0].symbol
    top = sorted_by_pnl[-1].symbol

    largest_holding_item = max(snapshot.holdings, key=lambda h: h.current_value)
    largest_holding = largest_holding_item.symbol
    largest_holding_pct = quantize_money(
        (largest_holding_item.current_value / snapshot.total_networth) * Decimal("100.00")
    )

    # Equity vs Debt classification (reclassifying Debt/Liquid/Hybrid MFs accurately)
    breakdown = compute_asset_breakdown(snapshot.holdings)
    equity_val = breakdown.equity_value
    debt_val = breakdown.debt_value
    total_eq_debt = equity_val + debt_val

    if total_eq_debt > Decimal("0.00"):
        eq_ratio = int(
            ((equity_val / total_eq_debt) * Decimal("100")).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        debt_ratio = 100 - eq_ratio
        ratio_str = f"{eq_ratio}:{debt_ratio}"
    else:
        ratio_str = "0:0"

    return ValuationMetrics(
        account_id=snapshot.account_id,
        total_networth=snapshot.total_networth,
        total_invested=snapshot.total_invested,
        total_unrealized_pnl=snapshot.total_unrealized_pnl,
        total_unrealized_pnl_pct=snapshot.total_unrealized_pnl_pct,
        top_performer=top,
        worst_performer=worst,
        largest_holding=largest_holding,
        largest_holding_pct=largest_holding_pct,
        equity_debt_ratio=ratio_str,
    )
