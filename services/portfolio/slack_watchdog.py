# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Canonical Portfolio Engine WatchDog Slack Integration Module."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Dict, List, Literal, Optional, Tuple
import urllib.request

from pydantic import BaseModel

from services.portfolio.cio_valves import compute_rebalance_plan, quantize_for_asset
from services.portfolio.sync_engine import resolve_writable_state_dir

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_SNAPSHOT_TTL_SECONDS = 86400

_DEFAULT_REPO_STATE_DIR = Path(__file__).resolve().parent / ".state"


def get_state_dir() -> Path:
    """Resolves the active writable portfolio state directory."""
    return resolve_writable_state_dir(_DEFAULT_REPO_STATE_DIR)


STATE_DIR = get_state_dir()
_INITIAL_STATE_DIR = STATE_DIR
PORTFOLIO_SNAPSHOT_FILE = STATE_DIR / "unified_portfolio_snapshot.json"
_INITIAL_PORTFOLIO_SNAPSHOT_FILE = PORTFOLIO_SNAPSHOT_FILE
PORTFOLIO_HISTORY_FILE = STATE_DIR / "portfolio_snapshots.json"
_INITIAL_PORTFOLIO_HISTORY_FILE = PORTFOLIO_HISTORY_FILE
GROWW_HOLDINGS_FILE = STATE_DIR / "groww_holdings.json"
_INITIAL_GROWW_HOLDINGS_FILE = GROWW_HOLDINGS_FILE
CIO_MARKET_PILLARS_FILE = STATE_DIR / "cio_market_pillars.json"
_INITIAL_CIO_MARKET_PILLARS_FILE = CIO_MARKET_PILLARS_FILE
KITE_SESSION_FILE = STATE_DIR / "kite_session.json"
_INITIAL_KITE_SESSION_FILE = KITE_SESSION_FILE
GROWW_SESSION_FILE = STATE_DIR / "groww_session.json"
_INITIAL_GROWW_SESSION_FILE = GROWW_SESSION_FILE

KITE_AUTH_FILE = Path.home() / ".mcp-auth/mcp-remote-v1/5085524d3449724d0520659e3585cf97_tokens.json"
INDMONEY_AUTH_FILE = Path.home() / ".mcp-auth/mcp-remote-v1/707b272c1596b9b9d8b297fef1811bfd_tokens.json"

DEFAULT_CHANNEL_ID = "C0CKZNZHQ5V"  # #tuli-portfolio-pulse


def _resolve_state_file(current_path: Path, initial_path: Path, filename: str) -> Path:
    """Resolves a state file, honoring test monkeypatches, env overrides, and fallback dir."""
    if current_path != initial_path:
        return current_path
    if (os.environ.get("FDE_PORTFOLIO_STATE_DIR") or "").strip():
        return get_state_dir() / filename
    if STATE_DIR != _INITIAL_STATE_DIR:
        return STATE_DIR / filename
    if current_path.is_file():
        return current_path
    fallback_path = Path.home() / ".fde_state" / "portfolio" / filename
    if fallback_path.is_file():
        return fallback_path
    return current_path


def load_unified_snapshot() -> Dict[str, Any]:
    """Loads latest multi-broker snapshot from disk."""
    snapshot_file = _resolve_state_file(
        PORTFOLIO_SNAPSHOT_FILE,
        _INITIAL_PORTFOLIO_SNAPSHOT_FILE,
        "unified_portfolio_snapshot.json",
    )
    if not snapshot_file.exists():
        return {}
    return json.loads(snapshot_file.read_text(encoding="utf-8"), parse_float=Decimal)


def load_groww_holdings() -> Dict[str, Any]:
    """Loads Groww holdings from disk."""
    holdings_file = _resolve_state_file(
        GROWW_HOLDINGS_FILE,
        _INITIAL_GROWW_HOLDINGS_FILE,
        "groww_holdings.json",
    )
    if not holdings_file.exists():
        return {}
    return json.loads(holdings_file.read_text(encoding="utf-8"), parse_float=Decimal)


def load_cio_market_pillars() -> dict[str, Any] | None:
    """Loads persisted CIO Market Pillars JSON, quarantining corrupt payloads safely."""
    pillars_file = _resolve_state_file(
        CIO_MARKET_PILLARS_FILE,
        _INITIAL_CIO_MARKET_PILLARS_FILE,
        "cio_market_pillars.json",
    )
    if not pillars_file.is_file():
        return None
    try:
        data = json.loads(
            pillars_file.read_text(encoding="utf-8"),
            parse_float=Decimal,
        )
        if not isinstance(data, dict):
            raise ValueError(
                f"CIO market pillars JSON root must be an object: {pillars_file}"
            )
        return data
    except Exception as exc:
        corrupt_path = pillars_file.with_suffix(
            f".corrupt.{int(time.time())}.json"
        )
        shutil.move(str(pillars_file), str(corrupt_path))
        logging.getLogger(__name__).warning(
            "Quarantined corrupt CIO market pillars JSON to %s: %s",
            corrupt_path,
            exc,
        )
        return {
            "error": f"Corrupt CIO market pillars JSON quarantined to {corrupt_path.name}: {exc}"
        }


def _parse_iso_datetime_utc(raw_ts: Any) -> Optional[datetime]:
    """Parses an ISO-8601 string or numeric epoch into a UTC datetime, or None."""
    if raw_ts is None:
        return None
    if isinstance(raw_ts, (int, Decimal)) and not isinstance(raw_ts, bool):
        epoch = Decimal(raw_ts)
        if not epoch.is_finite():
            return None
        if epoch > Decimal("1000000000000"):
            epoch = epoch / Decimal("1000")
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc)
    if isinstance(raw_ts, str):
        cleaned = raw_ts.strip()
        if not cleaned:
            return None
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=IST).astimezone(timezone.utc)
        return dt.astimezone(timezone.utc)
    return None


def check_snapshot_freshness(
    snapshot: Dict[str, Any],
    now_dt: Optional[datetime] = None,
    max_age_seconds: int = DEFAULT_SNAPSHOT_TTL_SECONDS,
) -> Tuple[bool, str]:
    """Verifies portfolio snapshot freshness against TTL (default 24h)."""
    summary = snapshot.get("summary") if isinstance(snapshot.get("summary"), dict) else {}
    raw_ts = (
        snapshot.get("timestamp")
        or snapshot.get("updated_at")
        or snapshot.get("synced_at")
        or snapshot.get("generated_at")
        or snapshot.get("fetched_at_epoch")
        or summary.get("timestamp")
        or summary.get("updated_at")
        or summary.get("synced_at")
        or summary.get("fetched_at_epoch")
    )
    if raw_ts is None:
        return False, "STALE / TIMESTAMP MISSING ⚠️"
    try:
        snap_dt = _parse_iso_datetime_utc(raw_ts)
    except (ValueError, TypeError, OverflowError) as exc:
        logger.warning("Invalid portfolio snapshot timestamp %r: %s", raw_ts, exc)
        return False, "STALE / INVALID TIMESTAMP ⚠️"
    if snap_dt is None:
        return False, "STALE / INVALID TIMESTAMP ⚠️"

    ref_utc = (
        now_dt.astimezone(timezone.utc)
        if now_dt is not None and now_dt.tzinfo is not None
        else (now_dt.replace(tzinfo=IST).astimezone(timezone.utc) if now_dt is not None else datetime.now(timezone.utc))
    )
    age_seconds = int((ref_utc - snap_dt).total_seconds())
    if age_seconds > max_age_seconds:
        age_hours = max(1, age_seconds // 3600)
        ttl_hours = max(1, max_age_seconds // 3600)
        return False, f"STALE ({age_hours}h old > {ttl_hours}h TTL) 🔴"
    if age_seconds < 0:
        return True, "FRESH (Clock Skew) 🟢"
    age_mins = age_seconds // 60
    return True, f"FRESH ({age_mins}m old) 🟢"


def _evaluate_oauth_token_file(
    auth_file: Path,
    now_ts: int,
    missing_label: str,
) -> str:
    """Evaluates an OAuth JSON token file honestly without fabricating green status."""
    if not auth_file.exists():
        return missing_label
    try:
        data = json.loads(auth_file.read_text(encoding="utf-8"), parse_float=Decimal)
        if not isinstance(data, dict):
            return "UNAVAILABLE (Invalid Token Format) 🔴"
        raw_exp = data.get("expires_at")
        if raw_exp is not None:
            exp_val = Decimal(str(raw_exp))
            if exp_val > Decimal("1000000000000"):
                exp_val = exp_val / Decimal("1000")
            diff_sec = exp_val - Decimal(str(now_ts))
            if diff_sec <= Decimal("0"):
                if data.get("refresh_token"):
                    return "EXPIRED (Refresh Token Present) ⚠️"
                return "EXPIRED 🔴"
            diff_days = quantize_for_asset(diff_sec / Decimal("86400"), 1)
            if diff_days <= Decimal("1"):
                return f"Expiring Soon ({max(Decimal('0.1'), diff_days)}d left) ⚠️"
            return f"Active ({diff_days}d left) 🟢"
        if data.get("access_token"):
            return "Active (No Expiry Metadata) ⚠️"
        if data.get("refresh_token"):
            return "Refresh Only (Access Token Missing) ⚠️"
        return "UNAVAILABLE (Empty Token Payload) 🔴"
    except (OSError, ValueError, TypeError, InvalidOperation, json.JSONDecodeError) as exc:
        logger.warning("Failed to inspect auth token file %s: %s", auth_file, exc)
        return "UNAVAILABLE (Parse Error) 🔴"


def _evaluate_cdp_session_file(
    session_file: Path,
    token_key: str,
    timestamp_key: str,
    now_dt: datetime,
    max_age_seconds: int = DEFAULT_SNAPSHOT_TTL_SECONDS,
) -> str:
    """Evaluates local CDP session JSON file honestly."""
    if not session_file.exists():
        return "UNAVAILABLE (No CDP Session) 🔴"
    try:
        data = json.loads(session_file.read_text(encoding="utf-8"), parse_float=Decimal)
        if not isinstance(data, dict) or not data.get(token_key):
            return "UNAVAILABLE (Missing Token) 🔴"
        ts = _parse_iso_datetime_utc(data.get(timestamp_key))
        if ts is None:
            return "STALE (Missing Timestamp) ⚠️"
        age_seconds = int((now_dt - ts).total_seconds())
        if age_seconds > max_age_seconds:
            return f"STALE ({max(1, age_seconds // 3600)}h old) ⚠️"
        return "Active (CDP Session) 🟢"
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        logger.warning("Failed to inspect CDP session file %s: %s", session_file, exc)
        return "UNAVAILABLE (Parse Error) 🔴"


def get_token_health(now_ts: Optional[int] = None) -> Dict[str, str]:
    """Checks token expiration and session validity across brokers from real state."""
    eval_ts = int(time.time()) if now_ts is None else now_ts
    eval_dt = datetime.fromtimestamp(eval_ts, tz=timezone.utc)

    if KITE_AUTH_FILE.exists():
        kite_status = _evaluate_oauth_token_file(
            KITE_AUTH_FILE,
            eval_ts,
            "UNAVAILABLE (No Token/Session) 🔴",
        )
    else:
        kite_session_file = _resolve_state_file(
            KITE_SESSION_FILE,
            _INITIAL_KITE_SESSION_FILE,
            "kite_session.json",
        )
        kite_status = _evaluate_cdp_session_file(
            kite_session_file,
            token_key="enctoken",
            timestamp_key="synced_at",
            now_dt=eval_dt,
        )

    groww_session_file = _resolve_state_file(
        GROWW_SESSION_FILE,
        _INITIAL_GROWW_SESSION_FILE,
        "groww_session.json",
    )
    groww_status = _evaluate_cdp_session_file(
        groww_session_file,
        token_key="groww_token",
        timestamp_key="captured_at",
        now_dt=eval_dt,
    )

    indmoney_status = _evaluate_oauth_token_file(
        INDMONEY_AUTH_FILE,
        eval_ts,
        "UNAVAILABLE (No OAuth Token) 🔴",
    )

    return {
        "kite": kite_status,
        "groww": groww_status,
        "indmoney": indmoney_status,
    }


def compute_day_over_day_delta(current_networth: Decimal) -> Tuple[Decimal, Decimal]:
    """Calculates difference against previous historical snapshot."""
    history_file = _resolve_state_file(
        PORTFOLIO_HISTORY_FILE,
        _INITIAL_PORTFOLIO_HISTORY_FILE,
        "portfolio_snapshots.json",
    )
    if not history_file.exists():
        return Decimal("0.00"), Decimal("0.00")
    try:
        curr = quantize_for_asset(current_networth, 2)
        data = json.loads(history_file.read_text(encoding="utf-8"), parse_float=Decimal)
        if isinstance(data, list) and len(data) >= 2:
            raw_prev = data[-2].get("total_networth")
            prev_val = quantize_for_asset(curr if raw_prev is None else raw_prev, 2)
            delta_val = quantize_for_asset(curr - prev_val, 2)
            delta_pct = (
                quantize_for_asset((delta_val / prev_val) * Decimal("100"), 2)
                if prev_val > Decimal("0")
                else Decimal("0.00")
            )
            return delta_val, delta_pct
    except Exception as exc:
        logging.getLogger(__name__).warning("Failed to compute day-over-day delta: %s", exc)
    return Decimal("0.00"), Decimal("0.00")


def _extract_required_networth(snapshot: Dict[str, Any]) -> Decimal:
    summary = snapshot.get("summary", {})
    if isinstance(summary, dict) and summary.get("indmoney_total_networth") is not None:
        return quantize_for_asset(summary["indmoney_total_networth"], 2)
    if snapshot.get("total_networth") is not None:
        return quantize_for_asset(snapshot["total_networth"], 2)
    raise ValueError("Snapshot summary missing live indmoney_total_networth")


def load_golden_portfolio_fixture(fixture_path: Optional[Path] = None) -> Dict[str, Any]:
    """Loads canonical golden_portfolio.json fixture using Decimal parsing."""
    target = fixture_path or (Path(__file__).resolve().parent / "fixtures" / "golden_portfolio.json")
    return json.loads(target.read_text(encoding="utf-8"), parse_float=Decimal)


class DriftAlertReport(BaseModel):
    """Deterministic portfolio drift, concentration, and golden-baseline alert report."""

    networth_inr: Decimal
    baseline_networth_inr: Optional[Decimal] = None
    networth_drift_pct: Optional[Decimal] = None
    max_drift_pct: Decimal = Decimal("0.00")
    concentration_breaches: List[str]
    rebalance_orders: List[Dict[str, Any]]
    alerts: List[str]
    severity: Literal["OK", "WARN", "CRITICAL"]
    drift_detected: bool


def evaluate_portfolio_drift_alerts(
    snapshot: Dict[str, Any],
    target_weights: Optional[Dict[str, Decimal | int | str]] = None,
    drift_band_pct: Decimal = Decimal("5.00"),
    max_concentration_pct: Decimal = Decimal("30.00"),
    baseline_snapshot: Optional[Dict[str, Any]] = None,
    max_networth_drift_pct: Decimal = Decimal("10.00"),
) -> DriftAlertReport:
    """Evaluates allocation drift, single-asset concentration, and baseline networth drift."""
    networth = _extract_required_networth(snapshot)
    alerts: List[str] = []
    concentration_breaches: List[str] = []
    rebalance_orders: List[Dict[str, Any]] = []
    critical = False
    max_drift = Decimal("0.00")

    baseline_nw: Optional[Decimal] = None
    nw_drift_pct: Optional[Decimal] = None
    if baseline_snapshot is not None:
        baseline_nw = _extract_required_networth(baseline_snapshot)
        if baseline_nw > Decimal("0.00"):
            nw_drift_pct = quantize_for_asset(
                ((networth - baseline_nw) / baseline_nw) * Decimal("100"), 2
            )
            max_nw_thresh = quantize_for_asset(max_networth_drift_pct, 2)
            if abs(nw_drift_pct) > max_nw_thresh:
                critical = True
                alerts.append(
                    f"NETWORTH_DRIFT: ₹{networth:,.2f} vs baseline ₹{baseline_nw:,.2f} ({nw_drift_pct:+.2f}%)"
                )

    allocations = snapshot.get("allocations")
    if isinstance(allocations, list) and allocations:
        pct_sum = quantize_for_asset(
            sum(
                (quantize_for_asset(a.get("percentage_of_networth", 0), 2) for a in allocations),
                Decimal("0.00"),
            ),
            2,
        )
        if abs(pct_sum - Decimal("100.00")) > Decimal("0.05"):
            critical = True
            alerts.append(f"ALLOCATION_SUM_DRIFT: allocations sum to {pct_sum}% (expected 100.00%)")

    holdings = snapshot.get("holdings")
    max_conc = quantize_for_asset(max_concentration_pct, 2)
    if isinstance(holdings, list) and holdings and networth > Decimal("0.00"):
        for h in holdings:
            ac = str(h.get("asset_class") or "").strip().upper()
            if ac == "LIABILITY":
                continue
            sym = str(h.get("symbol") or "UNKNOWN").strip().upper()
            val = quantize_for_asset(h.get("current_value", 0), 2)
            pct = quantize_for_asset((val * Decimal("100")) / networth, 2)
            if pct > max_conc:
                critical = True
                breach_msg = f"{sym} ({pct}% > {max_conc}%)"
                concentration_breaches.append(breach_msg)
                alerts.append(f"CONCENTRATION_BREACH: {breach_msg}")

    if target_weights:
        rebalance_input: Any = None
        if isinstance(holdings, list) and holdings:
            rebalance_input = holdings
        elif isinstance(allocations, list) and allocations:
            rebalance_input = {
                str(a["asset_class"]): quantize_for_asset(a["total_current_value"], 2)
                for a in allocations
                if a.get("asset_class") is not None and a.get("total_current_value") is not None
            }

        if rebalance_input:
            plan = compute_rebalance_plan(
                holdings=rebalance_input,
                target_weights=target_weights,
                drift_band_pct=drift_band_pct,
            )
            for wt_info in plan.weights.values():
                abs_d = abs(wt_info["drift_pct"])
                if abs_d > max_drift:
                    max_drift = abs_d
            for order in plan.orders:
                order_dict = order.model_dump(mode="json")
                rebalance_orders.append(order_dict)
                alerts.append(
                    f"ALLOCATION_DRIFT: {order.action} {order.instrument} ₹{order.order_amount_inr:,.2f} "
                    f"(drift {order.drift_pct:+.2f}%)"
                )

    severity: Literal["OK", "WARN", "CRITICAL"] = (
        "CRITICAL" if critical else ("WARN" if alerts else "OK")
    )
    return DriftAlertReport(
        networth_inr=networth,
        baseline_networth_inr=baseline_nw,
        networth_drift_pct=nw_drift_pct,
        max_drift_pct=max_drift,
        concentration_breaches=concentration_breaches,
        rebalance_orders=rebalance_orders,
        alerts=alerts,
        severity=severity,
        drift_detected=len(alerts) > 0,
    )


def _build_drift_alerts_section(drift_report: DriftAlertReport) -> Dict[str, Any]:
    """Builds a Slack section block summarizing portfolio drift and risk alerts."""
    icon = "🚨" if drift_report.severity == "CRITICAL" else ("⚠️" if drift_report.severity == "WARN" else "🟢")
    alert_lines = (
        "\n".join(f"• `{a}`" for a in drift_report.alerts)
        if drift_report.alerts
        else "• `None (Within Target Drift & Concentration Guardrails)`"
    )
    nw_line = (
        f"  ·  *Baseline Drift:* `{drift_report.networth_drift_pct:+.2f}%`"
        if drift_report.networth_drift_pct is not None
        else ""
    )
    return {
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": (
                f"*{icon} Portfolio Drift & Guardrail Alerts*\n"
                f"• *Severity:* `{drift_report.severity}`  ·  *Max Allocation Drift:* `{drift_report.max_drift_pct:.2f}%`{nw_line}\n"
                f"{alert_lines}"
            ),
        },
    }


def _format_pillar_decimal(value: Any, prefix: str = "", suffix: str = "") -> str:
    """Formats a Decimal/int/str pillar reading without converting through float."""
    if value is None:
        return "N/A"
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, str)):
        raise TypeError(
            f"Exact Decimal/int/str required for CIO market pillar value, got {type(value).__name__}"
        )
    dec_val = value if isinstance(value, Decimal) else Decimal(str(value))
    return f"{prefix}{dec_val}{suffix}"


def _build_market_pillars_section(market_pillars: dict[str, Any]) -> Dict[str, Any]:
    """Builds a Slack section block summarizing CIO Market Pillars telemetry."""
    if "error" in market_pillars:
        return {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*🧭 CIO Market Pillars:* ⚠️ `{market_pillars['error']}`",
            },
        }

    regime = str(market_pillars.get("composite_regime") or "UNKNOWN")
    regime_icon = "🟢" if regime == "RISK_ON" else "🔴"
    stress_level = str(market_pillars.get("stress_level") or "UNKNOWN")

    liquidity = market_pillars.get("liquidity") or {}
    stress = market_pillars.get("stress") or {}

    usd_inr = _format_pillar_decimal(liquidity.get("usd_inr_spot"), prefix="₹")
    us_10y = _format_pillar_decimal(liquidity.get("us_10y_yield_pct"), suffix="%")
    cboe_vix = _format_pillar_decimal(stress.get("cboe_vix"))
    india_vix = _format_pillar_decimal(stress.get("india_vix"))

    action_flags = market_pillars.get("action_flags") or []
    alerts_list = [str(flag) for flag in action_flags]
    if not alerts_list:
        for key, label in (
            ("hedge_alert", "HEDGE_ALERT"),
            ("cash_drag_alert", "CASH_DRAG_ALERT"),
            ("concentration_alert", "CONCENTRATION_ALERT"),
            ("drawdown_alert", "DRAWDOWN_ALERT"),
        ):
            if market_pillars.get(key):
                alerts_list.append(label)
    alerts_text = ", ".join(alerts_list) if alerts_list else "None"

    return {
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": (
                "*🧭 CIO Market Pillars*\n"
                f"• *Regime:* {regime_icon} `{regime}`  ·  *Stress Level:* `{stress_level}`\n"
                f"• *USD/INR:* `{usd_inr}`  ·  *US 10Y:* `{us_10y}`\n"
                f"• *CBOE/India VIX:* `{cboe_vix}` / `{india_vix}`\n"
                f"• *Alerts:* `{alerts_text}`"
            ),
        },
    }


def build_portfolio_pulse_blocks(
    snapshot: Optional[Dict[str, Any]] = None,
    groww: Optional[Dict[str, Any]] = None,
    custom_dt: Optional[datetime] = None,
    fx_rate: Optional[Decimal] = None,
    market_pillars: dict[str, Any] | None = None,
    drift_report: Optional[DriftAlertReport] = None,
    target_weights: Optional[Dict[str, Decimal | int | str]] = None,
    drift_band_pct: Decimal = Decimal("5.00"),
    max_concentration_pct: Optional[Decimal] = None,
    baseline_snapshot: Optional[Dict[str, Any]] = None,
    max_networth_drift_pct: Decimal = Decimal("10.00"),
) -> List[Dict[str, Any]]:
    """Builds Slack Block Kit visual payload with date, time, day, and 4-job telemetry."""
    if snapshot is None:
        snapshot = load_unified_snapshot()
    if groww is None:
        groww = load_groww_holdings()

    summary = snapshot.get("summary", {}) if isinstance(snapshot.get("summary"), dict) else {}
    networth = _extract_required_networth(snapshot)
    holdings_list = snapshot.get("holdings") if isinstance(snapshot.get("holdings"), list) else []

    if summary:
        kite_val = quantize_for_asset(summary.get("kite_direct_equity_valuation", Decimal("0.00")) or Decimal("0.00"), 2)
        groww_stocks = quantize_for_asset(summary.get("groww_direct_equity_valuation", Decimal("0.00")) or Decimal("0.00"), 2)
        groww_mf = quantize_for_asset(summary.get("groww_mutual_funds_valuation", Decimal("0.00")) or Decimal("0.00"), 2)
        us_stocks = quantize_for_asset(summary.get("us_stocks_valuation", Decimal("0.00")) or Decimal("0.00"), 2)
        us_wallet = quantize_for_asset(summary.get("us_wallet_cash", Decimal("0.00")) or Decimal("0.00"), 2)
        gold = quantize_for_asset(summary.get("gold_valuation", Decimal("0.00")) or Decimal("0.00"), 2)
    else:
        kite_val = quantize_for_asset(
            sum(
                (quantize_for_asset(h.get("current_value", 0), 2) for h in holdings_list if str(h.get("asset_class", "")).upper() == "IND_STOCK"),
                Decimal("0.00"),
            ),
            2,
        )
        groww_stocks = Decimal("0.00")
        groww_mf = quantize_for_asset(
            sum(
                (quantize_for_asset(h.get("current_value", 0), 2) for h in holdings_list if str(h.get("asset_class", "")).upper() == "MUTUAL_FUND"),
                Decimal("0.00"),
            ),
            2,
        )
        us_stocks = quantize_for_asset(
            sum(
                (quantize_for_asset(h.get("current_value", 0), 2) for h in holdings_list if str(h.get("asset_class", "")).upper() == "US_STOCK"),
                Decimal("0.00"),
            ),
            2,
        )
        us_wallet = Decimal("0.00")
        gold = quantize_for_asset(
            sum(
                (quantize_for_asset(h.get("current_value", 0), 2) for h in holdings_list if str(h.get("asset_class", "")).upper() == "COMMODITY"),
                Decimal("0.00"),
            ),
            2,
        )

    groww_total = quantize_for_asset(groww_stocks + groww_mf, 2)
    us_total_inr = quantize_for_asset(us_stocks + us_wallet, 2)

    raw_fx = fx_rate if fx_rate is not None else summary.get("usd_inr_fx_rate")
    resolved_fx: Optional[Decimal] = None
    if raw_fx is not None:
        candidate_fx = raw_fx if isinstance(raw_fx, Decimal) else Decimal(str(raw_fx))
        if candidate_fx > Decimal("0"):
            resolved_fx = candidate_fx

    if resolved_fx is not None:
        us_total_usd = quantize_for_asset(us_total_inr / resolved_fx, 2)
        us_usd_display = f"~${us_total_usd:,.2f}"
    else:
        us_usd_display = "N/A (Live FX Required)"

    delta_val, delta_pct = compute_day_over_day_delta(networth)
    delta_sign = "+" if delta_val >= Decimal("0") else "-"
    delta_icon = "🟢" if delta_val >= Decimal("0") else "🔴"
    delta_text = (
        f"{delta_icon} *{delta_sign}₹{abs(delta_val):,.2f} ({delta_sign}{abs(delta_pct):.2f}%)*"
        if delta_val != Decimal("0")
        else "🟢 *Stable / Base Day*"
    )

    health = get_token_health()

    if custom_dt is not None:
        dt = (
            custom_dt.astimezone(IST)
            if custom_dt.tzinfo is not None
            else custom_dt.replace(tzinfo=IST)
        )
    else:
        dt = datetime.now(IST)
    day_name = dt.strftime("%A")
    date_str = dt.strftime("%d %b %Y")
    time_str = dt.strftime("%I:%M %p")

    is_fresh, freshness_label = check_snapshot_freshness(snapshot, now_dt=dt)

    raw_mf_pnl = summary.get("groww_mf_unrealized_pnl")
    if raw_mf_pnl is None:
        raw_mf_pnl = groww.get("groww_mf_unrealized_pnl") or groww.get("groww_mf_pnl")
    raw_mf_pnl_pct = summary.get("groww_mf_unrealized_pnl_pct")
    if raw_mf_pnl_pct is None:
        raw_mf_pnl_pct = groww.get("groww_mf_unrealized_pnl_pct") or groww.get("groww_mf_pnl_pct")

    if raw_mf_pnl is not None and raw_mf_pnl_pct is not None:
        mf_pnl_dec = quantize_for_asset(raw_mf_pnl, 2)
        mf_pct_dec = quantize_for_asset(raw_mf_pnl_pct, 2)
        mf_sign = "+" if mf_pnl_dec >= Decimal("0") else "-"
        mf_nav_note = f"_Overnight NAVs Computed ({mf_sign}₹{abs(mf_pnl_dec):,.2f} / {mf_sign}{abs(mf_pct_dec):.2f}%)_"
    else:
        mf_nav_note = "_Overnight NAVs (PnL UNAVAILABLE)_"

    mf_count = summary.get("groww_mf_count") or groww.get("mf_count")
    if mf_count is None and isinstance(groww.get("mutual_funds"), list):
        mf_count = len(groww["mutual_funds"])
    stocks_count = summary.get("groww_stocks_count") or groww.get("stocks_count")
    if stocks_count is None and isinstance(groww.get("stocks"), list):
        stocks_count = len(groww["stocks"])
    mf_label = f"{mf_count} MFs" if mf_count is not None else "MFs"
    stocks_label = f"{stocks_count} Stocks" if stocks_count is not None else "Stocks"

    kite_count = summary.get("kite_holdings_count")
    if kite_count is None and isinstance(snapshot.get("kite_holdings"), list):
        kite_count = len(snapshot["kite_holdings"])
    kite_scrip_text = (
        f"{kite_count} Indian Scrips" if kite_count is not None else "Scrips: N/A"
    )
    overall_health = (
        "Healthy (Fresh Snapshot) 🟢"
        if is_fresh and all("🟢" in v for v in health.values())
        else "DEGRADED / STALE ⚠️"
    )

    blocks: List[Dict[str, Any]] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": "🛡️ Portfolio Engine WatchDog · Morning Wealth Brief",
                "emoji": True,
            },
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"📅 *Day & Date:* `{day_name}, {date_str}`  ·  🕒 *Time:* `{time_str} IST`  ·  📍 *Channel:* `#tuli-portfolio-pulse`",
                }
            ],
        },
        {
            "type": "section",
            "fields": [
                {
                    "type": "mrkdwn",
                    "text": f"*💎 Total Unified Networth:*\n*₹{networth:,.2f}*",
                },
                {
                    "type": "mrkdwn",
                    "text": f"*📈 Day-over-Day Delta:*\n{delta_text}",
                },
            ],
        },
        {"type": "divider"},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "*🌙 Overnight Market & NAV Settlement*\n"
                    f"• 🇺🇸 *US Equities & Cash*: `₹{us_total_inr:,.2f}` ({us_usd_display}) · _Wall Street Close Settled_\n"
                    f"• 📑 *Mutual Funds (Groww/CAMS)*: `₹{groww_mf:,.2f}` · {mf_nav_note}\n"
                    f"• 🪙 *Digital Gold Vault*: `₹{gold:,.2f}` · _24K Gold Rate Synced_"
                ),
            },
        },
        {"type": "divider"},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "*🏛️ Multi-Broker Demat Breakdown*\n"
                    f"• 🟢 *Groww Demat*: `₹{groww_total:,.2f}` ({mf_label}: ₹{groww_mf:,.2f} · {stocks_label}: ₹{groww_stocks:,.2f})\n"
                    f"• 🟡 *Zerodha Kite OMS*: `₹{kite_val:,.2f}` ({kite_scrip_text} · {health['kite']})\n"
                    f"• 🔵 *INDmoney Portfolio*: `₹{networth:,.2f}` (Global Wealth & Tracked Indian CAS)"
                ),
            },
        },
        {"type": "divider"},
        {
            "type": "section",
            "fields": [
                {
                    "type": "mrkdwn",
                    "text": (
                        "*🔒 Session & Token Health:*\n"
                        f"• Kite MCP: `{health['kite']}`\n"
                        f"• Groww CDP: `{health['groww']}`\n"
                        f"• INDmoney: `{health['indmoney']}`"
                    ),
                },
                {
                    "type": "mrkdwn",
                    "text": (
                        "*⚡ SRE Daemon Status:*\n"
                        "• Job: `com.fde.portfolio.pulse`\n"
                        f"• Snapshot TTL: `{freshness_label}`\n"
                        f"• Status: `{overall_health}`"
                    ),
                },
            ],
        },
        {"type": "divider"},
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "🤖 *Portfolio Engine WatchDog* · Automated SRE Pulse · Type `@portfolio_engine_watc` in this channel for live queries",
                }
            ],
        },
    ]
    if market_pillars is not None:
        blocks.append(_build_market_pillars_section(market_pillars))
    resolved_drift = drift_report
    if resolved_drift is None and (
        target_weights is not None
        or max_concentration_pct is not None
        or baseline_snapshot is not None
    ):
        resolved_drift = evaluate_portfolio_drift_alerts(
            snapshot=snapshot,
            target_weights=target_weights,
            drift_band_pct=drift_band_pct,
            max_concentration_pct=(
                max_concentration_pct if max_concentration_pct is not None else Decimal("30.00")
            ),
            baseline_snapshot=baseline_snapshot,
            max_networth_drift_pct=max_networth_drift_pct,
        )
    if resolved_drift is not None:
        blocks.append(_build_drift_alerts_section(resolved_drift))
    return blocks


def _get_keychain_secret(service_name: str) -> str:
    """Retrieves a secret from macOS Keychain, returning empty string on failure."""
    try:
        return subprocess.check_output(
            ["security", "find-generic-password", "-w", "-s", service_name],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except Exception:
        return ""


def resolve_portfolio_pulse_channel(repo_root: Optional[Path] = None) -> str:
    """Resolves portfolio Slack channel from env, repo slack_config.json, Keychain, or fallback."""
    env_ch = (os.environ.get("PORTFOLIO_SLACK_CHANNEL") or "").strip()
    if env_ch:
        return env_ch
    root = repo_root or Path(__file__).resolve().parents[2]
    for rel in (".agents/slack_config.json", ".citc/slack_config.json"):
        cfg_path = root / rel
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                ch = (data.get("channels", {}) or {}).get("portfolio", "")
                if isinstance(ch, str) and ch.strip():
                    return ch.strip()
            except Exception:
                continue
    kc_ch = _get_keychain_secret("PORTFOLIO_SLACK_CHANNEL").strip()
    if kc_ch:
        return kc_ch
    return DEFAULT_CHANNEL_ID


def post_portfolio_pulse(
    webhook_url: Optional[str] = None,
    token: Optional[str] = None,
    channel: Optional[str] = None,
    custom_dt: Optional[datetime] = None,
) -> Tuple[bool, str]:
    """Dispatches real-time pulse strictly to #tuli-portfolio-pulse (C0CKZNZHQ5V) or configured portfolio channel."""
    resolved_default = resolve_portfolio_pulse_channel()
    target_channel = channel or resolved_default
    allowed_channels = {DEFAULT_CHANNEL_ID, resolved_default}
    if target_channel not in allowed_channels:
        return (
            False,
            f"Refusing non-portfolio channel {target_channel!r}; "
            f"only {DEFAULT_CHANNEL_ID} (#tuli-portfolio-pulse) is permitted",
        )

    bot_token = (
        token
        or os.environ.get("PORTFOLIO_SLACK_BOT_TOKEN", "")
        or _get_keychain_secret("PORTFOLIO_SLACK_BOT_TOKEN")
    ).strip()
    target_webhook = (
        webhook_url
        or os.environ.get("PORTFOLIO_SLACK_WEBHOOK_URL", "")
        or _get_keychain_secret("PORTFOLIO_SLACK_WEBHOOK_URL")
    ).strip()

    if not ((bot_token and target_channel) or target_webhook):
        return (
            False,
            "Missing dedicated PORTFOLIO_SLACK_BOT_TOKEN / PORTFOLIO_SLACK_WEBHOOK_URL "
            "(refusing generic SLACK_BOT_TOKEN to prevent VQ/MetaScuba drift)",
        )

    snapshot = load_unified_snapshot()
    groww = load_groww_holdings()
    market_pillars = load_cio_market_pillars()
    blocks = build_portfolio_pulse_blocks(
        snapshot,
        groww,
        custom_dt=custom_dt,
        market_pillars=market_pillars,
    )

    networth = _extract_required_networth(snapshot)

    payload: Dict[str, Any] = {
        "text": f"🛡️ Portfolio Engine WatchDog: Unified Networth ₹{networth:,.2f}",
        "blocks": blocks,
    }

    if bot_token and target_channel:
        payload["channel"] = target_channel
        url = "https://slack.com/api/chat.postMessage"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {bot_token}",
                "Content-Type": "application/json; charset=utf-8",
            },
        )
    else:
        url = target_webhook
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
        )

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = resp.read().decode("utf-8")
            res_obj = json.loads(data, parse_float=Decimal)
            if not res_obj.get("ok", True):
                return False, f"Slack API Error: {res_obj.get('error')}"
            return True, "Pulse posted successfully"
    except Exception as e:
        return False, str(e)


if __name__ == "__main__":
    ok, msg = post_portfolio_pulse()
    print(f"Status: ok={ok}, msg={msg}")
