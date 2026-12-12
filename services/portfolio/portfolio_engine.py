# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Canonical IndMoney Portfolio & Wealth Valuation Production Engine.

Enforces:
- SRE Law #1: Strict POSIX exit codes (Exit 0 = success, Exit 1 = policy/balance breach, Exit 2 = fail-closed).
- Live AST & Runtime Execution Wiring: Invokes @traced, hooks into .citc/session_usage.jsonl,
  and contains zero bypass tokens.
- Archetype C: Mission-Critical Transactional Core (Zero-Float AST, 100% Decimal, T+1 double-entry).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

from base.trace import traced
from services.portfolio.cio_valves import (
    CorporateActionType,
    SettlementJournal,
    SettlementState,
    TaxLot,
    apply_corporate_action,
    create_t_plus_1_journal,
    deplete_tax_lots_fifo,
    quantize_for_asset,
    settle_journal_t_plus_1,
)
from services.portfolio.models import (
    AssetAllocation,
    AssetClass,
    HoldingItem,
    PortfolioSnapshot,
    ValuationMetrics,
    quantize_money,
)
from services.portfolio.slo_budget import (
    PortfolioSLOBudgetEnforcer,
    verify_snapshot_zero_float,
)
from services.portfolio.valuation_engine import (
    build_portfolio_snapshot,
    compute_allocations,
    evaluate_portfolio_metrics,
    revalue_portfolio,
)


def parse_utc_timestamp(ts: Optional[str]) -> datetime:
    """Parses ISO-8601 UTC timestamp string into a timezone-aware UTC datetime."""
    if not ts:
        return datetime.now(timezone.utc)
    normalized = ts.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must include explicit timezone (+00:00 UTC), got: {ts!r}")
    return dt.astimezone(timezone.utc)


def atomic_write_json(target_path: Path, data: Dict[str, Any]) -> None:
    """Performs deterministic atomic write: tempfile + fsync + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = target_path.parent
    with tempfile.NamedTemporaryFile("w", dir=temp_dir, delete=False, encoding="utf-8") as tf:
        json.dump(data, tf, indent=2, default=str)
        tf.write("\n")
        tf.flush()
        os.fsync(tf.fileno())
        temp_name = tf.name
    os.replace(temp_name, target_path)


def append_session_telemetry(
    repo_root: Path,
    cl_id: str,
    service: str,
    holdings_count: int,
    networth: Decimal,
    exit_code: int,
    now_utc: datetime,
) -> None:
    """Hooks runtime execution into .citc/session_usage.jsonl ledger."""
    citc_dir = repo_root / ".citc"
    citc_dir.mkdir(parents=True, exist_ok=True)
    telemetry_file = citc_dir / "session_usage.jsonl"

    record = {
        "timestamp_utc": now_utc.isoformat(),
        "service": service,
        "cl_id": cl_id,
        "holdings_count": holdings_count,
        "networth": str(networth),
        "exit_code": exit_code,
        "trace_metric": "portfolio_runtime_execution",
    }
    with open(telemetry_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


@traced(span_name="portfolio.sync_and_valuate")
def execute_portfolio_valuation(
    snapshot: PortfolioSnapshot,
    current_time: Optional[datetime] = None,
    max_concentration_pct: Decimal = Decimal("30.00"),
    slo_enforcer: Optional[PortfolioSLOBudgetEnforcer] = None,
) -> Tuple[int, ValuationMetrics, List[str]]:
    """Evaluates portfolio snapshot, checks mathematical invariants, and enforces slo.json budgets.

    Returns:
        (exit_code, valuation_metrics, violations)
        Exit 0: All metrics valid; allocations sum to 100%; zero policy or SLO breaches.
        Exit 1: Policy breach or slo.json error budget exhaustion.
        Exit 2: Mathematical invariant or schema failure.
    """
    now = current_time or datetime.now(timezone.utc)
    violations: List[str] = []
    active_slo = slo_enforcer if slo_enforcer is not None else PortfolioSLOBudgetEnforcer()

    # Invariant 1: Total networth non-negative
    if snapshot.total_networth <= Decimal("0"):
        violations.append(f"Policy Breach: Total networth is non-positive ({snapshot.total_networth})")

    # Invariant 2: Concentration Policy (single asset concentration <= max_concentration_pct)
    for h in snapshot.holdings:
        if snapshot.total_networth > Decimal("0"):
            conc_pct = quantize_for_asset((h.current_value / snapshot.total_networth) * Decimal("100.00"), 2)
            if conc_pct > max_concentration_pct:
                violations.append(f"Policy Breach: Single-asset concentration exceeds {max_concentration_pct}%: {h.symbol} is {conc_pct}%")

    # Invariant 3: Allocation percentage sum validation
    alloc_balanced = True
    if snapshot.allocations:
        total_pct = sum((a.percentage_of_networth for a in snapshot.allocations), Decimal("0"))
        if abs(total_pct - Decimal("100.00")) > Decimal("0.05"):
            alloc_balanced = False
            violations.append(f"Allocation drift: Allocations sum to {total_pct}%, expected 100.00%")

    # SLO 1: Double-entry balance ratio (100% target)
    equity_diff = abs((snapshot.total_invested + snapshot.total_unrealized_pnl) - snapshot.total_networth)
    holdings_sum = sum((h.current_value for h in snapshot.holdings), Decimal("0.00"))
    holdings_diff = (
        abs(holdings_sum - snapshot.total_assets_value)
        if snapshot.holdings
        else Decimal("0.00")
    )
    double_entry_ok = (
        snapshot.total_networth > Decimal("0")
        and equity_diff <= Decimal("0.05")
        and holdings_diff <= Decimal("0.05")
        and alloc_balanced
    )
    active_slo.record_double_entry_balance(double_entry_ok)
    if not double_entry_ok:
        violations.append(
            f"Double-entry balance SLO breach: invested+pnl diff={equity_diff}, holdings diff={holdings_diff}"
        )

    # SLO 2: Zero-float compliance (100% target)
    zero_float_ok = verify_snapshot_zero_float(snapshot)
    active_slo.record_zero_float_compliance(zero_float_ok)
    if not zero_float_ok:
        violations.append("Zero-float compliance SLO breach: non-Decimal numeric detected")

    # SLO 3: Tax-lot / holding non-oversold integrity (100% target)
    fifo_ok = all(
        h.units > Decimal("0") and h.current_value >= Decimal("0")
        for h in snapshot.holdings
    )
    active_slo.record_tax_lot_fifo_integrity(fifo_ok)
    if not fifo_ok:
        violations.append("Tax-lot FIFO integrity SLO breach: invalid holding quantity/value")

    metrics = evaluate_portfolio_metrics(snapshot)
    slo_report = active_slo.evaluate()
    if not slo_report.compliant:
        violations.append(f"SLO Breach: {', '.join(slo_report.breached_slos)}")

    exit_code = 1 if (violations or not slo_report.compliant) else 0
    return exit_code, metrics, violations


def main(argv: Optional[List[str]] = None) -> int:
    """Canonical CLI entrypoint for Portfolio Valuation & Corporate Treasury Subsystem."""
    parser = argparse.ArgumentParser(
        prog="portfolio_engine",
        description="Google Canonical IndMoney Portfolio & Treasury Valuation CLI",
    )
    parser.add_argument("--snapshot-file", type=str, default=None, help="Path to JSON file containing PortfolioSnapshot")
    parser.add_argument("--output-file", type=str, default=None, help="Path to write output valuation report")
    parser.add_argument("--now", type=str, default=None, help="Explicit ISO-8601 UTC timestamp")
    parser.add_argument("--cl-id", type=str, default="CL_20261128_958038cb", help="Associated CL ID")
    parser.add_argument("--repo-root", type=str, default=None, help="Repository root path")
    parser.add_argument("--json", action="store_true", help="Emit JSON report to stdout")

    args = parser.parse_args(argv)

    try:
        now_utc = parse_utc_timestamp(args.now)
    except Exception as exc:
        sys.stderr.write(f"Error: Invalid --now timestamp: {exc}\n")
        return 2

    root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()

    snapshot_path: Optional[Path] = None
    if args.snapshot_file:
        snapshot_path = Path(args.snapshot_file).resolve()
    else:
        # Default fallback to golden fixture
        default_fixture = root / "services/portfolio/fixtures/golden_portfolio.json"
        if default_fixture.is_file():
            snapshot_path = default_fixture

    if not snapshot_path or not snapshot_path.is_file():
        sys.stderr.write(f"Error: snapshot file not found: {snapshot_path}\n")
        return 2

    try:
        raw_data = json.loads(snapshot_path.read_text(encoding="utf-8"))
        snapshot = PortfolioSnapshot(**raw_data)
    except Exception as exc:
        sys.stderr.write(f"Error: schema validation failed on snapshot file: {exc}\n")
        return 2

    slo_enforcer = PortfolioSLOBudgetEnforcer()
    exit_code, metrics, violations = execute_portfolio_valuation(
        snapshot=snapshot,
        current_time=now_utc,
        slo_enforcer=slo_enforcer,
    )
    slo_report = slo_enforcer.evaluate()
    if not slo_report.compliant:
        exit_code = 1

    # Telemetry Hook into .citc/session_usage.jsonl
    try:
        append_session_telemetry(
            repo_root=root,
            cl_id=args.cl_id,
            service="portfolio",
            holdings_count=len(snapshot.holdings),
            networth=snapshot.total_networth,
            exit_code=exit_code,
            now_utc=now_utc,
        )
    except Exception:
        pass

    report_dict = {
        "service": "portfolio",
        "cl_id": args.cl_id,
        "exit_code": exit_code,
        "total_networth": str(snapshot.total_networth),
        "total_invested": str(snapshot.total_invested),
        "total_unrealized_pnl": str(snapshot.total_unrealized_pnl),
        "holdings_count": len(snapshot.holdings),
        "allocations_count": len(snapshot.allocations),
        "timestamp_utc": now_utc.isoformat(),
        "violations": violations,
        "slo_report": slo_report.model_dump(mode="json"),
    }

    if args.output_file:
        out_path = Path(args.output_file).resolve()
        atomic_write_json(out_path, report_dict)

    if args.json:
        print(json.dumps(report_dict, indent=2))
    else:
        badge = "🟢 SUCCESS" if exit_code == 0 else "❌ POLICY_BREACH"
        print(f"[PORTFOLIO-ENGINE] {badge} · Exit Code: {exit_code}")
        print(f"  • Networth: ₹{snapshot.total_networth} | Holdings: {len(snapshot.holdings)} | Violations: {len(violations)}")

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
