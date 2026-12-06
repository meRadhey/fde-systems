# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Canonical Groww Session Bridge & Portfolio Synchronization Module."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import urllib.request

from base.locks import file_lock

try:
    import websockets
except ImportError:
    pass

logger = logging.getLogger(__name__)

CDP_VERSION_URL = "http://127.0.0.1:9222/json/version"
STATE_DIR = Path(__file__).resolve().parent / ".state"
GROWW_SESSION_FILE = STATE_DIR / "groww_session.json"


class GrowwBridgeError(RuntimeError):
    """Structured fail-closed error raised by Groww bridge operations."""


async def extract_groww_cookies_from_cdp(cdp_port: int = 9222) -> Dict[str, str]:
    """Extracts active Groww session cookies and JWT from Chrome CDP."""
    url = f"http://127.0.0.1:{cdp_port}/json/version"
    with urllib.request.urlopen(url, timeout=3) as req:
        ver = json.loads(req.read().decode("utf-8"), parse_float=Decimal)
    ws_url = ver.get("webSocketDebuggerUrl")
    if not ws_url:
        raise GrowwBridgeError(f"CDP /json/version missing webSocketDebuggerUrl on port {cdp_port}")

    async with websockets.connect(ws_url) as ws:
        msg = {"id": 1, "method": "Storage.getCookies"}
        await ws.send(json.dumps(msg))
        resp = await ws.recv()
        data = json.loads(resp, parse_float=Decimal)
        if isinstance(data, dict) and data.get("error"):
            raise GrowwBridgeError(f"CDP Storage.getCookies error: {data['error']}")
        cookies = data.get("result", {}).get("cookies", [])
        return {
            c["name"]: c["value"]
            for c in cookies
            if "groww.in" in c.get("domain", "")
        }


def fetch_groww_stocks(auth_token: str) -> List[Dict[str, Any]]:
    """Retrieves live equity holdings from Groww API; raises GrowwBridgeError on failure."""
    if not auth_token:
        raise GrowwBridgeError("Cannot fetch Groww stocks with empty auth_token")
    url = "https://groww.in/v1/api/stocks_data/v1/user/holdings"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {auth_token}",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            data = json.loads(res.read().decode("utf-8"), parse_float=Decimal)
    except Exception as exc:
        logger.error("Failed to fetch Groww stocks: %s", exc)
        raise GrowwBridgeError(f"Groww stocks API failed: {exc}") from exc

    if not isinstance(data, dict) or "userHoldings" not in data or not isinstance(data["userHoldings"], list):
        raise GrowwBridgeError("Groww stocks API response missing 'userHoldings' list")
    return data["userHoldings"]


def fetch_groww_mutual_funds(auth_token: str) -> List[Dict[str, Any]]:
    """Retrieves live mutual fund investments from Groww API; raises GrowwBridgeError on failure."""
    if not auth_token:
        raise GrowwBridgeError("Cannot fetch Groww mutual funds with empty auth_token")
    url = "https://groww.in/v1/api/mutual_funds/v1/user/holdings"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {auth_token}",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            data = json.loads(res.read().decode("utf-8"), parse_float=Decimal)
    except Exception as exc:
        logger.error("Failed to fetch Groww mutual funds: %s", exc)
        raise GrowwBridgeError(f"Groww mutual funds API failed: {exc}") from exc

    if not isinstance(data, dict) or "holdings" not in data or not isinstance(data["holdings"], list):
        raise GrowwBridgeError("Groww mutual funds API response missing 'holdings' list")
    return data["holdings"]


def sync_groww_session() -> Tuple[bool, str, Dict[str, Any]]:
    """Discovers active Groww session in Chrome CDP, saves state, and verifies access."""
    try:
        cookies = asyncio.run(extract_groww_cookies_from_cdp())
    except Exception as exc:
        logger.warning("Error connecting to CDP for Groww sync: %s", exc)
        return False, f"Error connecting to CDP: {exc}", {"error": str(exc)}

    token = cookies.get("groww_token") or cookies.get("token")
    if not token:
        msg = "No active groww_token found in Chrome CDP"
        logger.warning(msg)
        return False, msg, {"error": msg}

    GROWW_SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "groww_token": token,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "total_cookies": len(cookies),
    }
    tmp_path = GROWW_SESSION_FILE.with_suffix(".tmp")
    with file_lock(str(GROWW_SESSION_FILE.with_suffix(".lock"))):
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, GROWW_SESSION_FILE)
    return True, "Groww session captured successfully", payload


def _parse_groww_decimal(
    raw: Dict[str, Any],
    keys: Tuple[str, ...],
    field_name: str,
    *,
    allow_zero: bool = False,
    allow_negative: bool = False,
    required: bool = True,
) -> Optional[Decimal]:
    """Parses a finite Decimal from the first non-None key in a Groww payload."""
    val: Any = None
    for key in keys:
        if raw.get(key) is not None:
            val = raw[key]
            break
    if val is None:
        if required:
            raise ValueError(f"Missing {field_name} in Groww holding")
        return None
    if isinstance(val, bool):
        raise ValueError(f"Boolean forbidden for Groww {field_name}: {val!r}")
    if isinstance(val, str):
        cleaned = val.strip()
        if not cleaned:
            if required:
                raise ValueError(f"Empty {field_name} in Groww holding")
            return None
        val_str = cleaned
    else:
        val_str = str(val).strip()
    try:
        dec = val if isinstance(val, Decimal) else Decimal(val_str)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric {field_name} in Groww holding: {val!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite {field_name} in Groww holding: {val!r}")
    if allow_negative:
        return dec
    if allow_zero:
        if dec < Decimal("0"):
            raise ValueError(f"Negative {field_name} forbidden in Groww holding: {dec}")
    else:
        if dec <= Decimal("0"):
            raise ValueError(f"Groww {field_name} must be strictly positive, got {dec}")
    return dec


def _quantize_money(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def normalize_groww_holding(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Normalizes a raw Groww equity or mutual fund holding into canonical dict (pure Decimal)."""
    if not isinstance(raw, dict):
        raise ValueError(f"Groww holding must be a dict, got {type(raw).__name__}")

    explicit_type = str(raw.get("asset_type") or raw.get("asset_class") or "").strip().upper()
    is_mf = explicit_type in ("MUTUAL_FUND", "MF") or bool(
        raw.get("schemeName")
        or raw.get("folioNumber")
        or raw.get("currentNav") is not None
        or raw.get("averageNav") is not None
        or raw.get("avgNav") is not None
        or raw.get("nav") is not None
        or raw.get("latestNav") is not None
    )

    symbol = next(
        (
            str(raw[k]).strip().upper()
            for k in ("tradingSymbol", "symbol", "nseScriptCode", "bseScriptCode", "schemeCode", "schemeName")
            if raw.get(k) and str(raw[k]).strip()
        ),
        "",
    )
    if not symbol:
        raise ValueError("Missing symbol/tradingSymbol/schemeName in Groww holding")

    isin = str(raw.get("isin") or raw.get("ISIN") or "").strip().upper()
    name = next(
        (
            str(raw[k]).strip()
            for k in ("schemeName", "companyName", "name", "tradingSymbol", "symbol")
            if raw.get(k) and str(raw[k]).strip()
        ),
        symbol,
    )

    units = _parse_groww_decimal(raw, ("units", "quantity"), "units", allow_zero=False, required=True)
    assert units is not None

    avg_price = _parse_groww_decimal(
        raw,
        ("averagePrice", "averageNav", "avgNav", "avg_price", "buy_price"),
        "avg_price",
        allow_zero=False,
        required=False,
    )
    if avg_price is None:
        invested = _parse_groww_decimal(
            raw,
            ("investedAmount", "amountInvested", "invested_value"),
            "investedAmount",
            allow_zero=False,
            required=True,
        )
        assert invested is not None
        avg_price = (invested / units).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

    current_price = _parse_groww_decimal(
        raw,
        ("currentNav", "nav", "latestNav", "ltp", "closingPrice", "current_price"),
        "current_price",
        allow_zero=True,
        required=True,
    )
    assert current_price is not None

    day_change = _parse_groww_decimal(
        raw, ("day_change", "dayChange"), "day_change", allow_negative=True, required=False
    )
    day_change_pct = _parse_groww_decimal(
        raw, ("day_change_pct", "dayChangePerc"), "day_change_pct", allow_negative=True, required=False
    )

    asset_type = explicit_type or ("MUTUAL_FUND" if is_mf else "IND_STOCK")
    currency = str(raw.get("currency") or "INR").strip().upper() or "INR"
    exchange = str(raw.get("exchange") or ("BSE_MF" if is_mf else "NSE")).strip().upper()

    return {
        "holding_id": raw.get("holding_id") or (f"GROWW-{isin}" if isin else f"GROWW-{symbol}"),
        "symbol": symbol,
        "isin": isin,
        "name": name,
        "asset_type": asset_type,
        "units": units,
        "avg_price": avg_price,
        "current_price": current_price,
        "day_change": _quantize_money(day_change) if day_change is not None else Decimal("0.00"),
        "day_change_pct": _quantize_money(day_change_pct) if day_change_pct is not None else Decimal("0.00"),
        "currency": currency,
        "exchange": exchange,
        "sector": raw.get("sector") or raw.get("category"),
    }


def normalize_groww_holdings(raw_holdings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalizes a list of raw Groww equity/MF holdings deterministically."""
    return [normalize_groww_holding(item) for item in raw_holdings]
