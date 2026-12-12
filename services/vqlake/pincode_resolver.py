#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/pincode_resolver.py
Deterministic India Post Pincode & GST State Resolver with SQLite Directory Cache.
Bypasses LLM guesswork with local SQLite `pincode_directory` (<1ms, Rs 0),
bidirectional lookup, postal circle prefix mappings, and optional online cache fill.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

logger = logging.getLogger("vqlake.pincode_resolver")

# Merchant origin: Delhi (DL, 07)
MERCHANT_STATE_CODE = "07"
DEFAULT_PINCODE_DB_PATH = Path.home() / ".vqlake" / "pincode_directory.db"

# Sub-prefix 3-digit overrides
POSTAL_3DIGIT_MAP: Dict[str, tuple[str, str]] = {
    "160": ("Chandigarh", "04"),
    "248": ("Uttarakhand", "05"),
    "249": ("Uttarakhand", "05"),
    "263": ("Uttarakhand", "05"),
    "403": ("Goa", "30"),
    "500": ("Telangana", "36"),
    "501": ("Telangana", "36"),
    "502": ("Telangana", "36"),
    "503": ("Telangana", "36"),
    "504": ("Telangana", "36"),
    "505": ("Telangana", "36"),
    "506": ("Telangana", "36"),
    "507": ("Telangana", "36"),
    "508": ("Telangana", "36"),
    "509": ("Telangana", "36"),
    "831": ("Jharkhand", "20"),
    "832": ("Jharkhand", "20"),
    "833": ("Jharkhand", "20"),
    "834": ("Jharkhand", "20"),
}

# 2-digit circle mappings
POSTAL_2DIGIT_MAP: Dict[str, tuple[str, str]] = {
    "11": ("Delhi", "07"),
    "12": ("Haryana", "06"),
    "13": ("Haryana", "06"),
    "14": ("Punjab", "03"),
    "15": ("Punjab", "03"),
    "16": ("Punjab", "03"),
    "17": ("Himachal Pradesh", "02"),
    "18": ("Jammu and Kashmir", "01"),
    "19": ("Jammu and Kashmir", "01"),
    "20": ("Uttar Pradesh", "09"),
    "21": ("Uttar Pradesh", "09"),
    "22": ("Uttar Pradesh", "09"),
    "23": ("Uttar Pradesh", "09"),
    "24": ("Uttar Pradesh", "09"),
    "25": ("Uttar Pradesh", "09"),
    "26": ("Uttar Pradesh", "09"),
    "27": ("Uttar Pradesh", "09"),
    "28": ("Uttar Pradesh", "09"),
    "30": ("Rajasthan", "08"),
    "31": ("Rajasthan", "08"),
    "32": ("Rajasthan", "08"),
    "33": ("Rajasthan", "08"),
    "34": ("Rajasthan", "08"),
    "36": ("Gujarat", "24"),
    "37": ("Gujarat", "24"),
    "38": ("Gujarat", "24"),
    "39": ("Gujarat", "24"),
    "40": ("Maharashtra", "27"),
    "41": ("Maharashtra", "27"),
    "42": ("Maharashtra", "27"),
    "43": ("Maharashtra", "27"),
    "44": ("Maharashtra", "27"),
    "45": ("Madhya Pradesh", "23"),
    "46": ("Madhya Pradesh", "23"),
    "47": ("Madhya Pradesh", "23"),
    "48": ("Madhya Pradesh", "23"),
    "49": ("Chhattisgarh", "22"),
    "50": ("Andhra Pradesh", "37"),
    "51": ("Andhra Pradesh", "37"),
    "52": ("Andhra Pradesh", "37"),
    "53": ("Andhra Pradesh", "37"),
    "56": ("Karnataka", "29"),
    "57": ("Karnataka", "29"),
    "58": ("Karnataka", "29"),
    "59": ("Karnataka", "29"),
    "60": ("Tamil Nadu", "33"),
    "61": ("Tamil Nadu", "33"),
    "62": ("Tamil Nadu", "33"),
    "63": ("Tamil Nadu", "33"),
    "64": ("Tamil Nadu", "33"),
    "67": ("Kerala", "32"),
    "68": ("Kerala", "32"),
    "69": ("Kerala", "32"),
    "70": ("West Bengal", "19"),
    "71": ("West Bengal", "19"),
    "72": ("West Bengal", "19"),
    "73": ("West Bengal", "19"),
    "74": ("West Bengal", "19"),
    "75": ("Odisha", "21"),
    "76": ("Odisha", "21"),
    "77": ("Odisha", "21"),
    "78": ("Assam", "18"),
    "79": ("Assam", "18"),
    "80": ("Bihar", "10"),
    "81": ("Bihar", "10"),
    "82": ("Bihar", "10"),
    "83": ("Bihar", "10"),
    "84": ("Bihar", "10"),
    "85": ("Bihar", "10"),
}

CITY_DIRECTORY: Dict[str, tuple[str, str, str]] = {
    "ludhiana": ("Punjab", "03", "141001"),
    "amritsar": ("Punjab", "03", "143001"),
    "jalandhar": ("Punjab", "03", "144001"),
    "kurnool": ("Andhra Pradesh", "37", "518001"),
    "jaipur": ("Rajasthan", "08", "302001"),
    "pune": ("Maharashtra", "27", "411001"),
    "mumbai": ("Maharashtra", "27", "400001"),
    "kochi": ("Kerala", "32", "682001"),
    "ernakulam": ("Kerala", "32", "682001"),
    "bankura": ("West Bengal", "19", "722101"),
    "kolkata": ("West Bengal", "19", "700001"),
    "delhi": ("Delhi", "07", "110001"),
    "new delhi": ("Delhi", "07", "110001"),
    "hyderabad": ("Telangana", "36", "500001"),
    "bengaluru": ("Karnataka", "29", "560001"),
    "bangalore": ("Karnataka", "29", "560001"),
    "chennai": ("Tamil Nadu", "33", "600001"),
    "ahmedabad": ("Gujarat", "24", "380001"),
}

STATE_CODE_MAP: Dict[str, str] = {
    "jammu and kashmir": "01",
    "himachal pradesh": "02",
    "punjab": "03",
    "chandigarh": "04",
    "uttarakhand": "05",
    "haryana": "06",
    "delhi": "07",
    "rajasthan": "08",
    "uttar pradesh": "09",
    "bihar": "10",
    "assam": "18",
    "west bengal": "19",
    "jharkhand": "20",
    "odisha": "21",
    "chhattisgarh": "22",
    "madhya pradesh": "23",
    "gujarat": "24",
    "maharashtra": "27",
    "karnataka": "29",
    "goa": "30",
    "kerala": "32",
    "tamil nadu": "33",
    "telangana": "36",
    "andhra pradesh": "37",
}

# Offline India Post seed dataset: (pincode, area, city, district, state, state_code, is_primary)
OFFLINE_PINCODE_SEED: Tuple[Tuple[str, str, str, str, str, str, int], ...] = (
    ("500088", "Pocharam", "Hyderabad", "Medchal-Malkajgiri", "Telangana", "36", 1),
    ("500088", "Uppal Industrial Area", "Hyderabad", "Medchal-Malkajgiri", "Telangana", "36", 0),
    ("500039", "Uppal", "Hyderabad", "Medchal-Malkajgiri", "Telangana", "36", 1),
    ("500001", "Hyderabad GPO", "Hyderabad", "Hyderabad", "Telangana", "36", 1),
    ("110020", "Okhla Phase II", "New Delhi", "South Delhi", "Delhi", "07", 1),
    ("110020", "Okhla Industrial Area", "New Delhi", "South Delhi", "Delhi", "07", 0),
    ("110044", "Okhla Phase III", "New Delhi", "South Delhi", "Delhi", "07", 1),
    ("110025", "Okhla Village", "New Delhi", "South Delhi", "Delhi", "07", 1),
    ("110019", "Kalkaji", "New Delhi", "South Delhi", "Delhi", "07", 1),
    ("110017", "Malviya Nagar", "New Delhi", "South Delhi", "Delhi", "07", 1),
    ("110001", "Connaught Place", "New Delhi", "Central Delhi", "Delhi", "07", 1),
    ("110036", "Alipur", "New Delhi", "North Delhi", "Delhi", "07", 1),
    ("110086", "Krishan Vihar", "New Delhi", "North West Delhi", "Delhi", "07", 1),
    ("722101", "Bankura", "Bankura", "Bankura", "West Bengal", "19", 1),
    ("686662", "Koothattukulam", "Ernakulam", "Ernakulam", "Kerala", "32", 1),
    ("682001", "Kochi", "Kochi", "Ernakulam", "Kerala", "32", 1),
    ("414001", "Ahmednagar", "Ahmednagar", "Ahmednagar", "Maharashtra", "27", 1),
    ("400001", "Fort", "Mumbai", "Mumbai", "Maharashtra", "27", 1),
    ("411001", "Pune GPO", "Pune", "Pune", "Maharashtra", "27", 1),
    ("302001", "Jaipur GPO", "Jaipur", "Jaipur", "Rajasthan", "08", 1),
    ("141001", "Ludhiana", "Ludhiana", "Ludhiana", "Punjab", "03", 1),
    ("143001", "Amritsar", "Amritsar", "Amritsar", "Punjab", "03", 1),
    ("144001", "Jalandhar", "Jalandhar", "Jalandhar", "Punjab", "03", 1),
    ("518001", "Kurnool", "Kurnool", "Kurnool", "Andhra Pradesh", "37", 1),
    ("700001", "BBD Bagh", "Kolkata", "Kolkata", "West Bengal", "19", 1),
    ("560001", "Bengaluru GPO", "Bengaluru", "Bengaluru Urban", "Karnataka", "29", 1),
    ("600001", "Chennai GPO", "Chennai", "Chennai", "Tamil Nadu", "33", 1),
    ("380001", "Ahmedabad GPO", "Ahmedabad", "Ahmedabad", "Gujarat", "24", 1),
    ("226001", "Lucknow GPO", "Lucknow", "Lucknow", "Uttar Pradesh", "09", 1),
    ("201301", "Noida Sector 1", "Noida", "Gautam Buddha Nagar", "Uttar Pradesh", "09", 1),
    ("122001", "Gurugram", "Gurugram", "Gurugram", "Haryana", "06", 1),
    ("160001", "Chandigarh Sector 1", "Chandigarh", "Chandigarh", "Chandigarh", "04", 1),
    ("403001", "Panaji", "Panaji", "North Goa", "Goa", "30", 1),
    ("834001", "Ranchi GPO", "Ranchi", "Ranchi", "Jharkhand", "20", 1),
    ("800001", "Patna GPO", "Patna", "Patna", "Bihar", "10", 1),
    ("751001", "Bhubaneswar GPO", "Bhubaneswar", "Khordha", "Odisha", "21", 1),
    ("781001", "Guwahati GPO", "Guwahati", "Kamrup Metropolitan", "Assam", "18", 1),
    ("462001", "Bhopal GPO", "Bhopal", "Bhopal", "Madhya Pradesh", "23", 1),
    ("492001", "Raipur GPO", "Raipur", "Raipur", "Chhattisgarh", "22", 1),
    ("248001", "Dehradun GPO", "Dehradun", "Dehradun", "Uttarakhand", "05", 1),
    ("171001", "Shimla GPO", "Shimla", "Shimla", "Himachal Pradesh", "02", 1),
    ("180001", "Jammu", "Jammu", "Jammu", "Jammu and Kashmir", "01", 1),
)

_CONN_CACHE: Dict[Tuple[int, str], sqlite3.Connection] = {}
_SEEDED_DBS: set[Tuple[int, str]] = set()


def _normalize_token_text(text: str) -> str:
    return re.sub(r"[^a-z0-9\s]+", " ", (text or "").lower()).strip()


def _city_aliases(city: str) -> set[str]:
    norm = _normalize_token_text(city)
    if norm in ("delhi", "new delhi"):
        return {"delhi", "new delhi"}
    if norm in ("bengaluru", "bangalore"):
        return {"bengaluru", "bangalore"}
    return {norm} if norm else set()


def _state_info_from_name(state_name: str, fallback_pin: Optional[str] = None) -> tuple[str, str]:
    key = (state_name or "").strip().lower()
    if key in STATE_CODE_MAP:
        return state_name.strip().title(), STATE_CODE_MAP[key]
    if fallback_pin and len(fallback_pin) == 6 and fallback_pin.isdigit():
        info = POSTAL_3DIGIT_MAP.get(fallback_pin[:3]) or POSTAL_2DIGIT_MAP.get(fallback_pin[:2])
        if info:
            return info
    return (state_name or "Unknown").strip() or "Unknown", "00"


class PincodeResolver:
    """Deterministic postal & GST resolver backed by SQLite `pincode_directory`."""

    @classmethod
    def _get_connection(cls, db_path: Optional[Path] = None) -> sqlite3.Connection:
        target = Path(db_path) if db_path is not None else DEFAULT_PINCODE_DB_PATH
        key = (os.getpid(), str(target))
        conn = _CONN_CACHE.get(key)
        if conn is not None and target.exists():
            return conn
        target.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(target), check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pincode_directory (
                pincode TEXT NOT NULL,
                area TEXT NOT NULL,
                city TEXT NOT NULL,
                district TEXT NOT NULL,
                state TEXT NOT NULL,
                state_code TEXT NOT NULL,
                is_primary INTEGER NOT NULL DEFAULT 1,
                source TEXT NOT NULL DEFAULT 'seed',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (pincode, area)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pincode_dir_pin ON pincode_directory(pincode, is_primary DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pincode_dir_city ON pincode_directory(lower(city), lower(area))"
        )
        conn.commit()
        _CONN_CACHE[key] = conn
        return conn

    @classmethod
    def ensure_directory_seeded(cls, db_path: Optional[Path] = None) -> int:
        """Idempotently seeds offline India Post dataset into SQLite `pincode_directory`."""
        target = Path(db_path) if db_path is not None else DEFAULT_PINCODE_DB_PATH
        key = (os.getpid(), str(target))
        if key in _SEEDED_DBS and target.exists():
            return 0
        conn = cls._get_connection(target)
        now_iso = datetime.now(timezone.utc).isoformat()
        rows = [
            (pin, area, city, district, state, st_code, is_primary, "seed", now_iso)
            for pin, area, city, district, state, st_code, is_primary in OFFLINE_PINCODE_SEED
        ]
        cur = conn.executemany(
            """
            INSERT OR IGNORE INTO pincode_directory
                (pincode, area, city, district, state, state_code, is_primary, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
        _SEEDED_DBS.add(key)
        return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0

    @classmethod
    def _lookup_sqlite_by_pincode(
        cls,
        pincode: str,
        db_path: Optional[Path] = None,
    ) -> Optional[Dict[str, Any]]:
        cls.ensure_directory_seeded(db_path=db_path)
        conn = cls._get_connection(db_path=db_path)
        row = conn.execute(
            """
            SELECT pincode, area, city, district, state, state_code, source
            FROM pincode_directory
            WHERE pincode = ?
            ORDER BY is_primary DESC, area ASC
            LIMIT 1
            """,
            (pincode,),
        ).fetchone()
        if not row:
            return None
        pin, area, city, district, st_name, st_code, _src = row
        return {
            "pincode": pin,
            "area": area,
            "city": city,
            "district": district,
            "state": st_name,
            "state_code": st_code,
            "tax_type": "CGST_SGST" if st_code == MERCHANT_STATE_CODE else "IGST",
            "confidence": 1.0,
            "source": "sqlite_cache",
            "status": "RESOLVED",
            "hold": False,
            "exit_code": 0,
        }

    @classmethod
    def _fetch_and_cache_postalpincode_api(
        cls,
        pincode: str,
        db_path: Optional[Path] = None,
    ) -> Optional[Dict[str, Any]]:
        """Optional fallback querying api.postalpincode.in only when explicitly enabled & online."""
        url = f"https://api.postalpincode.in/pincode/{pincode}"
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, ValueError, TimeoutError) as exc:
            logger.debug("Optional India Post API lookup skipped for %s: %s", pincode, exc)
            return None

        if not isinstance(data, list) or not data:
            return None
        first = data[0] if isinstance(data[0], dict) else {}
        if first.get("Status") != "Success":
            return None
        offices = first.get("PostOffice") or []
        if not isinstance(offices, list) or not offices:
            return None

        conn = cls._get_connection(db_path=db_path)
        now_iso = datetime.now(timezone.utc).isoformat()
        primary_result: Optional[Dict[str, Any]] = None
        for idx, office in enumerate(offices):
            if not isinstance(office, dict):
                continue
            area = str(office.get("Name") or "").strip() or "Unknown"
            city = str(office.get("Block") or office.get("Division") or office.get("District") or "").strip()
            district = str(office.get("District") or city).strip()
            raw_state = str(office.get("State") or "").strip()
            st_name, st_code = _state_info_from_name(raw_state, fallback_pin=pincode)
            conn.execute(
                """
                INSERT OR REPLACE INTO pincode_directory
                    (pincode, area, city, district, state, state_code, is_primary, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (pincode, area, city, district, st_name, st_code, 1 if idx == 0 else 0, "api_postalpincode", now_iso),
            )
            if idx == 0:
                primary_result = {
                    "pincode": pincode,
                    "area": area,
                    "city": city,
                    "district": district,
                    "state": st_name,
                    "state_code": st_code,
                    "tax_type": "CGST_SGST" if st_code == MERCHANT_STATE_CODE else "IGST",
                    "confidence": 1.0,
                    "source": "api_postalpincode",
                    "status": "RESOLVED",
                    "hold": False,
                    "exit_code": 0,
                }
        conn.commit()
        return primary_result

    @classmethod
    def extract_pincode(cls, text: str) -> Optional[str]:
        """Extracts 6-digit pin code handling clean or spaced patterns."""
        if not text:
            return None
        m = re.search(r"\b([1-9][0-9]{5})\b", text)
        if m:
            return m.group(1)

        m_spaced = re.search(r"\b([1-9])\s*(\d)\s*(\d)\s*[- ]*\s*(\d)\s*(\d)\s*(\d)\b", text)
        if m_spaced:
            return "".join(m_spaced.groups())

        return None

    @classmethod
    def resolve(
        cls,
        pincode: Optional[str] = None,
        city: Optional[str] = None,
        state: Optional[str] = None,
        text: Optional[str] = None,
        db_path: Optional[Path] = None,
        allow_online_fallback: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Deterministically resolves Pincode -> {area, city, district, state, state_code, tax_type}."""
        pin = pincode or (cls.extract_pincode(text) if text else None)
        if pin and len(pin) == 6 and pin.isdigit():
            # 1. Fast SQLite `pincode_directory` lookup (<1ms, Rs 0, offline)
            cached = cls._lookup_sqlite_by_pincode(pin, db_path=db_path)
            if cached is not None:
                return cached

            # 2. Optional online api.postalpincode.in lookup ONLY when enabled & outside unit tests
            online_enabled = (
                allow_online_fallback
                if allow_online_fallback is not None
                else (not bool(os.getenv("PYTEST_CURRENT_TEST")))
            )
            if online_enabled:
                fetched = cls._fetch_and_cache_postalpincode_api(pin, db_path=db_path)
                if fetched is not None:
                    return fetched

            # 3. Deterministic 3-digit / 2-digit India Post circle fallback
            p3 = pin[:3]
            p2 = pin[:2]
            state_info = POSTAL_3DIGIT_MAP.get(p3) or POSTAL_2DIGIT_MAP.get(p2)
            if state_info:
                st_name, st_code = state_info
                return {
                    "pincode": pin,
                    "area": "",
                    "city": (city or "").strip(),
                    "district": "",
                    "state": st_name,
                    "state_code": st_code,
                    "tax_type": "CGST_SGST" if st_code == MERCHANT_STATE_CODE else "IGST",
                    "confidence": 0.98,
                    "source": "postal_prefix",
                    "status": "RESOLVED",
                    "hold": False,
                    "exit_code": 0,
                }

        # 4. City directory fallback (only when explicit unknown pincode wasn't given)
        if city and not (pin and len(pin) == 6 and pin.isdigit()):
            c_key = city.lower().strip()
            if c_key in CITY_DIRECTORY:
                st_name, st_code, canonical_pin = CITY_DIRECTORY[c_key]
                return {
                    "pincode": canonical_pin,
                    "area": "",
                    "city": city.strip().title(),
                    "district": "",
                    "state": st_name,
                    "state_code": st_code,
                    "tax_type": "CGST_SGST" if st_code == MERCHANT_STATE_CODE else "IGST",
                    "confidence": 0.95,
                    "source": "city_directory",
                    "status": "RESOLVED",
                    "hold": False,
                    "exit_code": 0,
                }

        # 5. State name fallback (only when explicit unknown pincode wasn't given)
        if state and not (pin and len(pin) == 6 and pin.isdigit()):
            s_key = state.lower().strip()
            if s_key in STATE_CODE_MAP:
                st_code = STATE_CODE_MAP[s_key]
                return {
                    "pincode": pin or "000000",
                    "area": "",
                    "city": (city or "").strip(),
                    "district": "",
                    "state": state.title(),
                    "state_code": st_code,
                    "tax_type": "CGST_SGST" if st_code == MERCHANT_STATE_CODE else "IGST",
                    "confidence": 0.90,
                    "source": "state_map",
                    "status": "RESOLVED",
                    "hold": False,
                    "exit_code": 0,
                }

        # 6. Unknown / invalid pincode -> deterministic Exit 1 HOLD signal
        return {
            "pincode": pin,
            "area": "",
            "city": "",
            "district": "",
            "state": "Unknown",
            "state_code": "00",
            "tax_type": "IGST",
            "confidence": 0.0,
            "source": "unknown",
            "status": "HELD",
            "hold": True,
            "exit_code": 1,
            "reason": "UNKNOWN_PINCODE",
        }

    @classmethod
    def reverse_lookup(
        cls,
        area: Optional[str] = None,
        city: Optional[str] = None,
        state: Optional[str] = None,
        limit: int = 3,
        db_path: Optional[Path] = None,
    ) -> List[Dict[str, Any]]:
        """Deterministically returns up to 3 candidate pincodes for (area, city, state)."""
        cls.ensure_directory_seeded(db_path=db_path)
        conn = cls._get_connection(db_path=db_path)
        rows = conn.execute(
            """
            SELECT pincode, area, city, district, state, state_code, is_primary, source
            FROM pincode_directory
            ORDER BY is_primary DESC, pincode ASC, area ASC
            """
        ).fetchall()

        norm_area = _normalize_token_text(area or "")
        area_tokens = [tok for tok in norm_area.split() if tok]
        city_set = _city_aliases(city or "")
        norm_state = _normalize_token_text(state or "")

        if not norm_area and not city_set and not norm_state:
            return []

        best_by_pin: Dict[str, Dict[str, Any]] = {}
        for pin, r_area, r_city, r_district, r_state, st_code, is_primary, src in rows:
            r_area_norm = _normalize_token_text(r_area)
            r_city_norm = _normalize_token_text(r_city)
            r_dist_norm = _normalize_token_text(r_district)
            r_state_norm = _normalize_token_text(r_state)

            score = 0
            area_matched = False
            if norm_area:
                if r_area_norm == norm_area:
                    score += 100
                    area_matched = True
                elif norm_area in r_area_norm or r_area_norm in norm_area:
                    score += 60
                    area_matched = True
                else:
                    r_tokens = set(r_area_norm.split())
                    overlap = sum(1 for tok in area_tokens if tok in r_tokens)
                    if overlap > 0:
                        score += overlap * 25
                        area_matched = True

            city_matched = False
            if city_set:
                if r_city_norm in city_set or r_dist_norm in city_set:
                    score += 50
                    city_matched = True
                elif any(c in r_city_norm or c in r_dist_norm for c in city_set):
                    score += 30
                    city_matched = True

            state_matched = False
            if norm_state and norm_state == r_state_norm:
                score += 15
                state_matched = True

            if score <= 0:
                continue
            if norm_area and city_set and not (area_matched or city_matched):
                continue
            if norm_area and not city_set and not area_matched:
                continue
            if city_set and not norm_area and not city_matched:
                continue
            if norm_state and not (area_matched or city_matched or state_matched):
                continue

            cand = {
                "pincode": pin,
                "area": r_area,
                "city": r_city,
                "district": r_district,
                "state": r_state,
                "state_code": st_code,
                "score": score,
                "is_primary": int(is_primary),
                "source": src,
            }
            existing = best_by_pin.get(pin)
            if existing is None or cand["score"] > existing["score"]:
                best_by_pin[pin] = cand

        ranked = sorted(
            best_by_pin.values(),
            key=lambda item: (-item["score"], -item["is_primary"], item["pincode"]),
        )
        bounded_limit = max(1, min(int(limit), 3))
        return [
            {k: v for k, v in item.items() if k != "is_primary"}
            for item in ranked[:bounded_limit]
        ]


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Pincode Resolver")
    parser.add_argument("--pincode", type=str, help="Pincode to resolve")
    parser.add_argument("--area", type=str, help="Area for reverse lookup")
    parser.add_argument("--city", type=str, help="City for reverse lookup")
    parser.add_argument("--db-path", type=Path, default=None, help="SQLite directory path")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    if args.area or args.city:
        candidates = PincodeResolver.reverse_lookup(
            area=args.area,
            city=args.city,
            db_path=args.db_path,
        )
        print(json.dumps({"candidates": candidates, "exit_code": 0 if candidates else 1}, indent=2))
        sys.exit(0 if candidates else 1)

    if args.pincode:
        res = PincodeResolver.resolve(args.pincode, db_path=args.db_path)
        print(json.dumps(res, indent=2))
        sys.exit(int(res.get("exit_code", 0)))

    parser.print_help()
    sys.exit(2)
