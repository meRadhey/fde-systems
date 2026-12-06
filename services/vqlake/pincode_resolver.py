#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/pincode_resolver.py
Deterministic India Post Pincode & GST State Resolver.
Bypasses LLM guesswork with exact postal circle prefix mappings and GST state codes.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

# Merchant origin: Delhi (DL, 07)
MERCHANT_STATE_CODE = "07"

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
}

STATE_CODE_MAP: Dict[str, str] = {
    "punjab": "03",
    "delhi": "07",
    "rajasthan": "08",
    "uttar pradesh": "09",
    "bihar": "10",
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


class PincodeResolver:
    """Deterministic postal & GST resolver."""

    @classmethod
    def extract_pincode(cls, text: str) -> Optional[str]:
        """Extracts 6-digit pin code handling clean or spaced patterns."""
        if not text:
            return None
        # 1. Clean 6 digits
        m = re.search(r"\b([1-9][0-9]{5})\b", text)
        if m:
            return m.group(1)

        # 2. Spaced digits e.g. "30 20 01" or "302-001"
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
    ) -> Dict[str, Any]:
        """Deterministically derives State, State Code, and GST tax type."""
        # 1. Try resolving via Pincode
        pin = pincode or (cls.extract_pincode(text) if text else None)
        if pin and len(pin) == 6 and pin.isdigit():
            p3 = pin[:3]
            p2 = pin[:2]
            state_info = POSTAL_3DIGIT_MAP.get(p3) or POSTAL_2DIGIT_MAP.get(p2)
            if state_info:
                st_name, st_code = state_info
                return {
                    "pincode": pin,
                    "state": st_name,
                    "state_code": st_code,
                    "tax_type": "CGST_SGST" if st_code == MERCHANT_STATE_CODE else "IGST",
                    "confidence": 1.0,
                }

        # 2. Try resolving via City directory
        if city:
            c_key = city.lower().strip()
            if c_key in CITY_DIRECTORY:
                st_name, st_code, canonical_pin = CITY_DIRECTORY[c_key]
                return {
                    "pincode": canonical_pin,
                    "state": st_name,
                    "state_code": st_code,
                    "tax_type": "CGST_SGST" if st_code == MERCHANT_STATE_CODE else "IGST",
                    "confidence": 0.95,
                }

        # 3. Try resolving via State name
        if state:
            s_key = state.lower().strip()
            if s_key in STATE_CODE_MAP:
                st_code = STATE_CODE_MAP[s_key]
                return {
                    "pincode": pin or "000000",
                    "state": state.title(),
                    "state_code": st_code,
                    "tax_type": "CGST_SGST" if st_code == MERCHANT_STATE_CODE else "IGST",
                    "confidence": 0.90,
                }

        return {
            "pincode": pin,
            "state": "Unknown",
            "state_code": "00",
            "tax_type": "IGST",
            "confidence": 0.0,
        }


if __name__ == "__main__":
    import argparse
    import json
    parser = argparse.ArgumentParser(description="Pincode Resolver")
    parser.add_argument("--pincode", type=str, help="Pincode to resolve")
    args = parser.parse_args()
    if args.pincode:
        print(json.dumps(PincodeResolver.resolve(args.pincode), indent=2))
