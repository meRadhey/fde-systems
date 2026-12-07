# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Canonical Zerodha Kite Session Bridge & OMS Synchronization Module."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from typing import Any, Dict, List, Optional, Tuple
import urllib.request

from base.locks import file_lock

try:
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except ImportError:
    pass

try:
    import websockets
except ImportError:
    pass

logger = logging.getLogger(__name__)

CHROME_DIR = Path.home() / "Library/Application Support/Google/Chrome"
CDP_VERSION_URL = "http://127.0.0.1:9222/json/version"
STATE_DIR = Path(__file__).resolve().parent / ".state"
SESSION_FILE = STATE_DIR / "kite_session.json"


class KiteBridgeError(RuntimeError):
    """Structured fail-closed error raised by Kite bridge operations."""


def get_safe_storage_key() -> bytes:
    """Retrieves Chrome Safe Storage master password from macOS Keychain."""
    cmd = ["security", "find-generic-password", "-w", "-s", "Chrome Safe Storage"]
    res = subprocess.check_output(cmd).strip()
    return res


def extract_kite_cookies(profile_name: str, safe_key: bytes) -> List[Dict[str, Any]]:
    """Extracts and decrypts Zerodha/Kite session cookies from Normal Chrome profile."""
    db_path = CHROME_DIR / profile_name / "Cookies"
    if not db_path.exists():
        return []

    tmp_db = f"/tmp/kite_chk_cookies_{profile_name.replace(' ', '_')}.db"
    shutil.copy2(db_path, tmp_db)
    wal = str(db_path) + "-wal"
    if os.path.exists(wal):
        try:
            shutil.copy2(wal, tmp_db + "-wal")
        except OSError as exc:
            logger.warning("Failed to copy Chrome Cookies WAL for %s: %s", profile_name, exc)

    salt = b"saltysalt"
    iv = b" " * 16
    key = hashlib.pbkdf2_hmac("sha1", safe_key, salt, 1003, 16)

    conn = sqlite3.connect(tmp_db)
    try:
        c = conn.cursor()
        c.execute(
            'SELECT name, encrypted_value, host_key, path, is_secure, is_httponly '
            'FROM cookies WHERE host_key LIKE "%zerodha%" OR host_key LIKE "%kite%"'
        )
        rows = c.fetchall()
    finally:
        conn.close()
        for path_to_clean in (tmp_db, tmp_db + "-wal", tmp_db + "-shm"):
            try:
                if os.path.exists(path_to_clean):
                    os.unlink(path_to_clean)
            except OSError:
                pass

    cookies = []
    for name, enc_val, host_key, path, is_secure, is_httponly in rows:
        if enc_val and enc_val.startswith(b"v10") and len(enc_val) > 3:
            cipher = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend())
            dec = cipher.decryptor()
            d = dec.update(enc_val[3:]) + dec.finalize()
            if not d:
                continue
            pad = d[-1]
            if pad < 1 or pad > 16 or len(d) - pad < 32:
                continue
            val = d[:-pad][32:].decode("utf-8", errors="ignore")
            cookies.append({
                "name": name,
                "value": val,
                "domain": host_key,
                "path": path,
                "secure": bool(is_secure),
                "httpOnly": bool(is_httponly),
            })
    return cookies


async def inject_cookies_to_cdp(cookies: List[Dict[str, Any]], cdp_port: int = 9222) -> bool:
    """Injects decrypted cookies into Chrome CDP instance via WebSocket."""
    if not cookies:
        logger.warning("Skipping CDP cookie injection: empty cookie list")
        return False
    try:
        url = f"http://127.0.0.1:{cdp_port}/json/version"
        with urllib.request.urlopen(url, timeout=3) as req:
            ver = json.loads(req.read().decode("utf-8"), parse_float=Decimal)
        ws_url = ver.get("webSocketDebuggerUrl")
        if not ws_url:
            raise KiteBridgeError(f"CDP /json/version missing webSocketDebuggerUrl on port {cdp_port}")

        async with websockets.connect(ws_url) as ws:
            msg = {"id": 1, "method": "Storage.setCookies", "params": {"cookies": cookies}}
            await ws.send(json.dumps(msg))
            resp_raw = await ws.recv()
            resp = json.loads(resp_raw, parse_float=Decimal)
            if isinstance(resp, dict) and resp.get("error"):
                raise KiteBridgeError(f"CDP Storage.setCookies failed: {resp['error']}")
            return True
    except Exception as exc:
        logger.error("Error injecting Kite cookies into CDP port %s: %s", cdp_port, exc)
        raise KiteBridgeError(f"CDP cookie injection failed: {exc}") from exc


def verify_kite_enctoken(enctoken: str) -> Dict[str, Any]:
    """Verifies enctoken against Kite OMS profile API; raises KiteBridgeError on failure."""
    if not enctoken:
        raise KiteBridgeError("Cannot verify empty Kite enctoken")
    url = "https://kite.zerodha.com/oms/user/profile"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"enctoken {enctoken}",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            data = json.loads(res.read().decode("utf-8"), parse_float=Decimal)
    except Exception as exc:
        logger.warning("Kite profile verification failed: %s", exc)
        raise KiteBridgeError(f"Kite profile verification request failed: {exc}") from exc

    if not isinstance(data, dict) or data.get("status") != "success":
        err_msg = data.get("message") if isinstance(data, dict) else "invalid payload"
        logger.warning("Kite profile verification rejected: %s", err_msg)
        raise KiteBridgeError(f"Kite profile verification rejected: {err_msg}")
    profile = data.get("data")
    if not isinstance(profile, dict) or not profile:
        raise KiteBridgeError("Kite profile verification returned empty profile data")
    return profile


def fetch_kite_holdings(enctoken: str) -> List[Dict[str, Any]]:
    """Retrieves live holdings array directly from Kite OMS API; raises KiteBridgeError on failure."""
    if not enctoken:
        raise KiteBridgeError("Cannot fetch Kite holdings with empty enctoken")
    url = "https://kite.zerodha.com/oms/portfolio/holdings"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"enctoken {enctoken}",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            data = json.loads(res.read().decode("utf-8"), parse_float=Decimal)
    except Exception as exc:
        logger.error("Error fetching holdings from Kite: %s", exc)
        raise KiteBridgeError(f"Kite holdings fetch failed: {exc}") from exc

    if not isinstance(data, dict) or data.get("status") != "success":
        err_msg = data.get("message") if isinstance(data, dict) else "invalid payload"
        logger.error("Kite holdings API returned non-success: %s", err_msg)
        raise KiteBridgeError(f"Kite holdings API error: {err_msg}")
    holdings = data.get("data")
    if not isinstance(holdings, list):
        raise KiteBridgeError("Kite holdings API missing list 'data'")
    return holdings


def sync_kite_session(profiles: Optional[List[str]] = None) -> Tuple[bool, str, Dict[str, Any]]:
    """Zero-touch synchronization of Kite session from Normal Chrome to CDP and local state."""
    target_profiles = profiles or ["Default", "Profile 1", "Profile 2", "Profile 3", "Profile 4"]
    try:
        safe_key = get_safe_storage_key()
    except Exception as exc:
        logger.error("Could not access Chrome Safe Storage: %s", exc)
        return False, f"Could not access Chrome Safe Storage: {exc}", {"error": str(exc)}

    found_cookies: List[Dict[str, Any]] = []
    active_profile = ""
    profile_errors: Dict[str, str] = {}
    for prof in target_profiles:
        c = extract_kite_cookies(prof, safe_key)
        enctoken = next((item["value"] for item in c if item["name"] == "enctoken"), None)
        if not enctoken:
            continue
        try:
            prof_data = verify_kite_enctoken(enctoken)
            if prof_data:
                found_cookies = c
                active_profile = prof
                break
        except KiteBridgeError as exc:
            profile_errors[prof] = str(exc)

    if not found_cookies:
        msg = "No active verified Kite session found in Normal Chrome profiles"
        logger.warning("%s (profile_errors=%s)", msg, profile_errors)
        return False, msg, {"errors": profile_errors}

    enctoken = next((item["value"] for item in found_cookies if item["name"] == "enctoken"), None)
    user_id = next((item["value"] for item in found_cookies if item["name"] == "user_id"), None)

    cdp_injected = False
    cdp_error: Optional[str] = None
    try:
        cdp_injected = asyncio.run(inject_cookies_to_cdp(found_cookies))
    except Exception as exc:
        cdp_error = str(exc)
        logger.warning("Kite CDP injection degraded (local session still persisted): %s", exc)

    # Save to canonical session file
    SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload: Dict[str, Any] = {
        "user_id": user_id,
        "enctoken": enctoken,
        "auth_header": f"enctoken {enctoken}",
        "profile_source": active_profile,
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "cdp_injected": cdp_injected,
    }
    if cdp_error is not None:
        payload["cdp_error"] = cdp_error

    tmp_path = SESSION_FILE.with_suffix(".tmp")
    with file_lock(str(SESSION_FILE.with_suffix(".lock"))):
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, SESSION_FILE)

    return True, f"Kite session synced successfully from {active_profile}", payload


def _parse_kite_decimal(
    raw: Dict[str, Any],
    keys: Tuple[str, ...],
    field_name: str,
    *,
    allow_zero: bool = False,
    allow_negative: bool = False,
    required: bool = True,
) -> Optional[Decimal]:
    """Parses a finite Decimal from the first non-None key in a Kite payload."""
    val: Any = None
    for key in keys:
        if raw.get(key) is not None:
            val = raw[key]
            break
    if val is None:
        if required:
            raise ValueError(f"Missing {field_name} in Kite holding")
        return None
    if isinstance(val, bool):
        raise ValueError(f"Boolean forbidden for Kite {field_name}: {val!r}")
    if isinstance(val, str):
        cleaned = val.strip()
        if not cleaned:
            if required:
                raise ValueError(f"Empty {field_name} in Kite holding")
            return None
        val_str = cleaned
    else:
        val_str = str(val).strip()
    try:
        dec = val if isinstance(val, Decimal) else Decimal(val_str)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric {field_name} in Kite holding: {val!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite {field_name} in Kite holding: {val!r}")
    if allow_negative:
        return dec
    if allow_zero:
        if dec < Decimal("0"):
            raise ValueError(f"Negative {field_name} forbidden in Kite holding: {dec}")
    else:
        if dec <= Decimal("0"):
            raise ValueError(f"Kite {field_name} must be strictly positive, got {dec}")
    return dec


def _quantize_money(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def normalize_kite_holding(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Normalizes a raw Kite OMS holding into canonical IndMoney-compatible dict (pure Decimal)."""
    if not isinstance(raw, dict):
        raise ValueError(f"Kite holding must be a dict, got {type(raw).__name__}")

    raw_sym = next(
        (str(raw[k]).strip() for k in ("tradingsymbol", "symbol") if raw.get(k) and str(raw[k]).strip()),
        "",
    )
    if not raw_sym:
        raise ValueError("Missing tradingsymbol/symbol in Kite holding")
    symbol = raw_sym.upper()
    isin = str(raw.get("isin") or raw.get("ISIN") or "").strip().upper()

    qty = _parse_kite_decimal(raw, ("quantity",), "quantity", allow_zero=True, required=False)
    t1_qty = _parse_kite_decimal(raw, ("t1_quantity",), "t1_quantity", allow_zero=True, required=False)
    if qty is not None or t1_qty is not None:
        units = (qty or Decimal("0")) + (t1_qty or Decimal("0"))
    else:
        units = _parse_kite_decimal(raw, ("units",), "units", allow_zero=False, required=True)
    if units is None or units <= Decimal("0"):
        raise ValueError(f"Kite holding {symbol} units must be strictly positive, got {units}")

    avg_price = _parse_kite_decimal(
        raw, ("average_price", "avg_price", "buy_price"), "avg_price", allow_zero=False, required=True
    )
    current_price = _parse_kite_decimal(
        raw, ("last_price", "ltp", "current_price"), "current_price", allow_zero=True, required=True
    )
    assert avg_price is not None and current_price is not None

    close_price = _parse_kite_decimal(raw, ("close_price",), "close_price", allow_zero=True, required=False)
    day_change = _parse_kite_decimal(
        raw, ("day_change",), "day_change", allow_negative=True, required=False
    )
    if day_change is not None:
        day_change = _quantize_money(day_change)
    elif close_price is not None and close_price > Decimal("0"):
        day_change = _quantize_money((current_price - close_price) * units)
    else:
        day_change = Decimal("0.00")

    day_change_pct = _parse_kite_decimal(
        raw, ("day_change_percentage", "day_change_pct"), "day_change_pct", allow_negative=True, required=False
    )
    if day_change_pct is not None:
        day_change_pct = _quantize_money(day_change_pct)
    elif close_price is not None and close_price > Decimal("0"):
        day_change_pct = _quantize_money(((current_price - close_price) / close_price) * Decimal("100"))
    else:
        day_change_pct = Decimal("0.00")

    name = str(raw.get("company_name") or raw.get("name") or symbol).strip() or symbol
    currency = str(raw.get("currency") or "INR").strip().upper() or "INR"
    exchange = str(raw.get("exchange") or "NSE").strip().upper() or "NSE"
    asset_type = str(raw.get("asset_type") or raw.get("asset_class") or "IND_STOCK").strip().upper()

    return {
        "holding_id": raw.get("holding_id") or (f"KITE-{isin}" if isin else f"KITE-{symbol}"),
        "symbol": symbol,
        "isin": isin,
        "name": name,
        "asset_type": asset_type,
        "units": units,
        "avg_price": avg_price,
        "current_price": current_price,
        "day_change": day_change,
        "day_change_pct": day_change_pct,
        "currency": currency,
        "exchange": exchange,
        "sector": raw.get("sector"),
    }


def normalize_kite_holdings(raw_holdings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalizes a list of raw Kite OMS holdings deterministically."""
    return [normalize_kite_holding(item) for item in raw_holdings]
