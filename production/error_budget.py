#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Error Budget Policy & Multi-Window SLO Burn-Rate Alerting Engine.

Implements Google SRE Workbook Chapter 5 canonical multi-window multi-burn-rate
alerting and error budget release gate policies for both RPC and AI/LLM services.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

TIER_1_THRESHOLD = 14.4  # Consumes 2% budget in 1 hour
TIER_2_THRESHOLD = 6.0   # Consumes 5% budget in 6 hours
DEFAULT_PERIOD_DAYS = 30


def parse_utc_timestamp(ts: str) -> datetime:
    """Parses ISO-8601 UTC timestamp string into timezone-aware datetime."""
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"Invalid timestamp string: {ts!r}")
    normalized = ts.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class WindowTelemetry:
    """Telemetry for a specific time window."""

    total_events: int
    bad_events: int

    def __post_init__(self) -> None:
        if self.total_events < 0:
            raise ValueError(f"total_events must be non-negative: {self.total_events}")
        if self.bad_events < 0:
            raise ValueError(f"bad_events must be non-negative: {self.bad_events}")
        if self.bad_events > self.total_events:
            raise ValueError(
                f"bad_events ({self.bad_events}) cannot exceed total_events ({self.total_events})"
            )

    @property
    def bad_ratio(self) -> float:
        """Fraction of bad events observed in window."""
        if self.total_events == 0:
            return 0.0
        return self.bad_events / float(self.total_events)


@dataclass(frozen=True)
class ErrorBudgetReport:
    """Complete evaluation report for error budget and burn-rate release gate."""

    service: str
    slo_target: float
    error_budget: float
    period_days: int
    cumulative_total_events: int
    cumulative_bad_events: int
    remaining_budget_pct: float
    burn_rates: Dict[str, float]
    tier_1_triggered: bool
    tier_2_triggered: bool
    period_exhausted: bool
    decision: str
    passed: bool
    exit_code: int
    emergency_override: Optional[str] = None
    ai_llm_metrics: Optional[Dict[str, Any]] = None
    details: List[str] = field(default_factory=list)


def calculate_burn_rate(bad_ratio: float, error_budget: float) -> float:
    """Calculates burn rate = observed_bad_ratio / error_budget."""
    if error_budget <= 0.0:
        raise ValueError(f"error_budget must be positive: {error_budget}")
    return bad_ratio / error_budget


def within_budget(estimated_cost_usd: float, fix_value_usd: float) -> bool:
    """Returns True iff 0 <= estimated_cost_usd <= fix_value_usd."""
    return 0 <= estimated_cost_usd <= fix_value_usd


def evaluate_error_budget(
    service: str,
    slo_target: float,
    windows: Dict[str, WindowTelemetry],
    cumulative_total_events: int,
    cumulative_bad_events: int,
    now_utc: datetime,
    period_days: int = DEFAULT_PERIOD_DAYS,
    emergency_p0_incident: Optional[str] = None,
    ai_llm_metrics: Optional[Dict[str, Any]] = None,
) -> ErrorBudgetReport:
    """Evaluates multi-window burn rates and overall period error budget."""
    if slo_target <= 0.0 or slo_target >= 1.0:
        raise ValueError(f"slo_target must be strictly between 0 and 1, got {slo_target}")
    if cumulative_total_events < 0:
        raise ValueError(f"cumulative_total_events cannot be negative: {cumulative_total_events}")
    if cumulative_bad_events < 0:
        raise ValueError(f"cumulative_bad_events cannot be negative: {cumulative_bad_events}")

    error_budget = 1.0 - slo_target
    details: List[str] = []

    # Calculate burn rates for standard windows
    burn_rates: Dict[str, float] = {}
    for win_name, win_data in windows.items():
        rate = calculate_burn_rate(win_data.bad_ratio, error_budget)
        burn_rates[win_name] = round(rate, 4)

    # Multi-window burn rate triggers (Google SRE Workbook Ch. 5)
    # Tier 1 (2% budget in 1h): burn_rate_1h >= 14.4 AND burn_rate_5m >= 14.4
    b_1h = burn_rates.get("1h", 0.0)
    b_5m = burn_rates.get("5m", 0.0)
    tier_1_triggered = (b_1h >= TIER_1_THRESHOLD) and (b_5m >= TIER_1_THRESHOLD)

    # Tier 2 (5% budget in 6h): burn_rate_6h >= 6.0 AND burn_rate_30m >= 6.0
    b_6h = burn_rates.get("6h", 0.0)
    b_30m = burn_rates.get("30m", 0.0)
    tier_2_triggered = (b_6h >= TIER_2_THRESHOLD) and (b_30m >= TIER_2_THRESHOLD)

    # Period Budget Exhaustion
    allowed_bad = cumulative_total_events * error_budget
    if allowed_bad <= 0.0:
        # If no events yet, budget is 100%
        remaining_budget_pct = 100.0 if cumulative_bad_events == 0 else 0.0
    else:
        spent_fraction = cumulative_bad_events / allowed_bad
        remaining_budget_pct = max(0.0, (1.0 - spent_fraction) * 100.0)

    period_exhausted = (cumulative_bad_events >= allowed_bad) if allowed_bad > 0 else (cumulative_bad_events > 0)

    # Check for AI/LLM SLO metrics violations if provided
    if ai_llm_metrics:
        total_inf = ai_llm_metrics.get("total_inferences", 0)
        lat_viols = ai_llm_metrics.get("latency_slo_violations", 0)
        tok_viols = ai_llm_metrics.get("token_ceiling_violations", 0)
        if total_inf > 0 and (lat_viols + tok_viols) > 0:
            ai_bad_ratio = (lat_viols + tok_viols) / float(total_inf)
            ai_burn_rate = calculate_burn_rate(ai_bad_ratio, error_budget)
            burn_rates["ai_inferences"] = round(ai_burn_rate, 4)
            if ai_burn_rate >= TIER_1_THRESHOLD:
                tier_1_triggered = True
                details.append(
                    f"AI inference burn rate {ai_burn_rate:.2f} exceeded Tier 1 threshold ({TIER_1_THRESHOLD})"
                )

    if tier_1_triggered:
        details.append(
            f"Tier 1 burn rate breached: 1h={b_1h:.2f} (>= {TIER_1_THRESHOLD}) AND 5m={b_5m:.2f} (>= {TIER_1_THRESHOLD})"
        )
    if tier_2_triggered:
        details.append(
            f"Tier 2 burn rate breached: 6h={b_6h:.2f} (>= {TIER_2_THRESHOLD}) AND 30m={b_30m:.2f} (>= {TIER_2_THRESHOLD})"
        )
    if period_exhausted:
        details.append(
            f"Period budget exhausted: remaining {remaining_budget_pct:.2f}% (cumulative bad {cumulative_bad_events} >= allowed {allowed_bad:.1f})"
        )

    # Determine Decision & Exit Code
    has_violation = tier_1_triggered or tier_2_triggered or period_exhausted

    if not has_violation:
        decision = "RELEASE_PERMITTED"
        passed = True
        exit_code = 0
    else:
        if emergency_p0_incident:
            decision = f"RELEASE_PERMITTED_EMERGENCY_OVERRIDE ({emergency_p0_incident})"
            passed = True
            exit_code = 0
            details.append(
                f"Emergency P0 Incident Override active: {emergency_p0_incident}. Non-P0 release freeze bypassed."
            )
        else:
            if tier_1_triggered:
                decision = "RELEASE_BLOCKED_TIER1_BURN_RATE"
            elif tier_2_triggered:
                decision = "RELEASE_BLOCKED_TIER2_BURN_RATE"
            else:
                decision = "RELEASE_BLOCKED_BUDGET_EXHAUSTED"
            passed = False
            exit_code = 1

    return ErrorBudgetReport(
        service=service,
        slo_target=slo_target,
        error_budget=error_budget,
        period_days=period_days,
        cumulative_total_events=cumulative_total_events,
        cumulative_bad_events=cumulative_bad_events,
        remaining_budget_pct=round(remaining_budget_pct, 2),
        burn_rates=burn_rates,
        tier_1_triggered=tier_1_triggered,
        tier_2_triggered=tier_2_triggered,
        period_exhausted=period_exhausted,
        decision=decision,
        passed=passed,
        exit_code=exit_code,
        emergency_override=emergency_p0_incident,
        ai_llm_metrics=ai_llm_metrics,
        details=details,
    )


def load_telemetry_json(raw: str) -> Dict[str, Any]:
    """Parses telemetry payload from JSON string or file."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Corrupt JSON telemetry: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Telemetry payload must be a JSON object, got {type(data).__name__}")

    if "service" not in data or not data["service"]:
        raise ValueError("Telemetry payload missing required 'service' field")
    if "slo_target" not in data:
        raise ValueError("Telemetry payload missing required 'slo_target' field")

    slo = float(data["slo_target"])
    if slo <= 0.0 or slo >= 1.0:
        raise ValueError(f"out-of-bounds SLO target: {slo}; must be between 0 and 1 exclusive")

    return data


def parse_windows_dict(win_data: Dict[str, Any]) -> Dict[str, WindowTelemetry]:
    """Parses window telemetry mapping."""
    windows: Dict[str, WindowTelemetry] = {}
    for k, v in win_data.items():
        if isinstance(v, dict):
            tot = int(v.get("total_events", 0))
            bad = int(v.get("bad_events", 0))
            windows[k] = WindowTelemetry(total_events=tot, bad_events=bad)
        elif isinstance(v, (list, tuple)) and len(v) == 2:
            windows[k] = WindowTelemetry(total_events=int(v[0]), bad_events=int(v[1]))
    return windows


def main(argv: Optional[List[str]] = None) -> int:
    """CLI contract runner for Error Budget & Multi-Window Burn-Rate Alerting:

    Exit 0: Healthy budget OR valid emergency P0 override.
    Exit 1: Tier 1/Tier 2 burn-rate breached or period error budget exhausted.
    Exit 2: Malformed JSON / missing arguments / out-of-bounds SLO.
    """
    parser = argparse.ArgumentParser(
        description="Google SRE Error Budget Policy & Multi-Window SLO Burn-Rate Gate."
    )
    parser.add_argument(
        "--telemetry",
        required=True,
        help="Path to telemetry JSON file or inline JSON string",
    )
    parser.add_argument(
        "--now",
        required=True,
        help="Explicit UTC timestamp ISO-8601 string (e.g. 2026-11-27T12:00:00Z)",
    )
    parser.add_argument(
        "--emergency-p0-incident",
        help="Emergency P0 Buganizer/incident ID to override release freeze (e.g. INC-10293)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output structured JSON verdict",
    )

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    # Parse --now
    try:
        now_utc = parse_utc_timestamp(args.now)
    except ValueError as exc:
        sys.stderr.write(f"Error: Invalid --now timestamp: {exc}\n")
        return 2

    # Load telemetry
    try:
        t_str = args.telemetry.strip()
        if t_str.startswith("{"):
            raw_telemetry = t_str
        else:
            raw_telemetry = Path(args.telemetry).read_text(encoding="utf-8")
        telemetry = load_telemetry_json(raw_telemetry)
    except Exception as exc:
        sys.stderr.write(f"Error loading --telemetry: {exc}\n")
        return 2

    try:
        service = telemetry["service"]
        slo_target = float(telemetry["slo_target"])
        period_days = int(telemetry.get("period_days", DEFAULT_PERIOD_DAYS))
        cum_total = int(telemetry.get("cumulative_total_events", 0))
        cum_bad = int(telemetry.get("cumulative_bad_events", 0))
        win_dict = telemetry.get("windows", {})
        windows = parse_windows_dict(win_dict)
        ai_llm_metrics = telemetry.get("ai_llm_metrics")

        report = evaluate_error_budget(
            service=service,
            slo_target=slo_target,
            windows=windows,
            cumulative_total_events=cum_total,
            cumulative_bad_events=cum_bad,
            now_utc=now_utc,
            period_days=period_days,
            emergency_p0_incident=args.emergency_p0_incident,
            ai_llm_metrics=ai_llm_metrics,
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    out_dict = {
        "service": report.service,
        "slo_target": report.slo_target,
        "error_budget": report.error_budget,
        "decision": report.decision,
        "passed": report.passed,
        "exit_code": report.exit_code,
        "remaining_budget_pct": report.remaining_budget_pct,
        "tier_1_triggered": report.tier_1_triggered,
        "tier_2_triggered": report.tier_2_triggered,
        "period_exhausted": report.period_exhausted,
        "burn_rates": report.burn_rates,
        "emergency_override": report.emergency_override,
        "details": report.details,
    }

    if args.json:
        print(json.dumps(out_dict, indent=2))
    else:
        symbol = "🟢 RELEASE PERMITTED" if report.passed else "❌ RELEASE BLOCKED"
        print(f"[ERROR-BUDGET] {symbol} · Exit Code: {report.exit_code}")
        print(f"  • Service: {report.service} | SLO: {report.slo_target * 100:.2f}% | Remaining Budget: {report.remaining_budget_pct:.2f}%")
        print(f"  • Decision: {report.decision}")
        if report.burn_rates:
            rates_str = ", ".join(f"{k}={v}x" for k, v in report.burn_rates.items())
            print(f"  • Multi-Window Burn Rates: {rates_str}")
        if report.details:
            print("  • Diagnostic Details:")
            for d in report.details:
                print(f"     - {d}")

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
