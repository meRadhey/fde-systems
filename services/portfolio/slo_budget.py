"""Portfolio Archetype C slo.json budget enforcer (100% Decimal, zero float)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Optional

from base.slo_budget import (
    SLOBudgetEnforcer as _BaseSLOBudgetEnforcer,
    SLOBudgetExceededError,
    SLOBudgetReport,
    SLOSpec,
    SLOTarget,
    SLOTargetEvaluation,
    load_slo_spec as _base_load_slo_spec,
)
from services.portfolio.models import PortfolioSnapshot

DEFAULT_SLO_PATH = Path(__file__).resolve().parent / "slo.json"

METRIC_DOUBLE_ENTRY_BALANCE = "portfolio_double_entry_equality_ratio"
METRIC_ZERO_FLOAT_AST = "portfolio_zero_float_ast_compliance"
METRIC_TAX_LOT_FIFO = "portfolio_tax_lot_fifo_compliance"

__all__ = [
    "DEFAULT_SLO_PATH",
    "METRIC_DOUBLE_ENTRY_BALANCE",
    "METRIC_ZERO_FLOAT_AST",
    "METRIC_TAX_LOT_FIFO",
    "SLOTarget",
    "SLOSpec",
    "SLOTargetEvaluation",
    "SLOBudgetReport",
    "SLOBudgetExceededError",
    "load_slo_spec",
    "verify_snapshot_zero_float",
    "PortfolioSLOBudgetEnforcer",
]


def load_slo_spec(slo_path: Optional[str | Path] = None) -> SLOSpec:
    path = Path(slo_path) if slo_path is not None else DEFAULT_SLO_PATH
    return _base_load_slo_spec(path)


def verify_snapshot_zero_float(snapshot: PortfolioSnapshot) -> bool:
    """Asserts all monetary/numeric fields on snapshot, holdings, and allocations are Decimal."""
    snapshot_fields = (
        snapshot.total_assets_value,
        snapshot.total_liabilities_value,
        snapshot.total_networth,
        snapshot.total_invested,
        snapshot.total_unrealized_pnl,
        snapshot.total_unrealized_pnl_pct,
        snapshot.day_pnl,
    )
    if any(not isinstance(val, Decimal) for val in snapshot_fields):
        return False
    for holding in snapshot.holdings:
        holding_fields = (
            holding.units,
            holding.avg_price,
            holding.current_price,
            holding.invested_value,
            holding.current_value,
            holding.unrealized_pnl,
            holding.unrealized_pnl_pct,
            holding.day_change,
            holding.day_change_pct,
        )
        if any(not isinstance(val, Decimal) for val in holding_fields):
            return False
    for alloc in snapshot.allocations:
        alloc_fields = (
            alloc.total_current_value,
            alloc.total_invested_value,
            alloc.total_unrealized_pnl,
            alloc.percentage_of_networth,
        )
        if any(not isinstance(val, Decimal) for val in alloc_fields):
            return False
    return True


class PortfolioSLOBudgetEnforcer(_BaseSLOBudgetEnforcer):
    """Enforces services/portfolio/slo.json double-entry, zero-float, and FIFO invariants."""

    def __init__(
        self,
        slo_path: Optional[str | Path] = None,
        spec: Optional[SLOSpec] = None,
    ) -> None:
        resolved_spec = spec if spec is not None else load_slo_spec(slo_path)
        super().__init__(spec=resolved_spec)

    def record_double_entry_balance(self, balanced: bool) -> None:
        self.record_event(METRIC_DOUBLE_ENTRY_BALANCE, bool(balanced))

    def record_zero_float_compliance(self, compliant: bool) -> None:
        self.record_event(METRIC_ZERO_FLOAT_AST, bool(compliant))

    def record_tax_lot_fifo_integrity(self, valid: bool) -> None:
        self.record_event(METRIC_TAX_LOT_FIFO, bool(valid))
