#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/sku_resolver.py
Deterministic SKU Catalog Alias & Name Resolver.
Maps noisy WhatsApp product tokens to canonical Zoho Books catalog item names.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, Optional, Tuple

DEFAULT_ZOHO_CATALOG_PATH = Path.home() / ".vqlake" / "zoho_items_catalog.json"

# Canonical alias mapping table (Lower-case normalized key -> Exact Zoho item name)
CANONICAL_SKU_MAP: Dict[str, str] = {
    # Goldbond series
    "goldbond testo 500": "Test Blend 500 — Goldbond Labs",
    "goldbond testo 500mg": "Test Blend 500 — Goldbond Labs",
    "goldbond testo": "Test Blend 500 — Goldbond Labs",
    "goldbond 500mg": "Test Blend 500 — Goldbond Labs",
    "goldbond 500": "Test Blend 500 — Goldbond Labs",
    "test blend 500": "Test Blend 500 — Goldbond Labs",
    "5 amino1mq": "5 Amino1MQ — Goldbond Labs",
    "5 amino1mq — goldbond labs": "5 Amino1MQ — Goldbond Labs",
    "amino 1mq": "5 Amino1MQ — Goldbond Labs",
    "amino1mq": "5 Amino1MQ — Goldbond Labs",

    # Termiva / Courier
    "termiva": "Termiva — VARENYAM HEALTHCARE",
    "termiva 15mg": "Termiva — VARENYAM HEALTHCARE",
    "termin": "Termiva — VARENYAM HEALTHCARE",
    "termin complimentary": "Termiva — VARENYAM HEALTHCARE",
    "courier": "Shipping & Handling / Courier Charge",
    "courier charge": "Shipping & Handling / Courier Charge",

    # Deca / Test C / Troikka
    "deca": "Deca 250mg — Russian Anabolic",
    "deca 250mg": "Deca 250mg — Russian Anabolic",
    "test c": "Test C 250 — Goldbond Labs",
    "test c 250": "Test C 250 — Goldbond Labs",
    "troikka": "Troikka — TROIKAA PHARMACEUTICAL",

    # Naprophen / Napro series
    "napro 25pc": "Naprophen 250mg",
    "napro": "Naprophen 250mg",
    "naprophen": "Naprophen 250mg",
    "naprophen 250mg": "Naprophen 250mg",

    # Mephro / Termang / Termiva
    "mephro": "Mephro — PROTECH TELELINKS",
    "termang": "Termang — ANG HEALTHCARE",

    # PureTech series
    "alpha amp 3000": "Alpha AMP 3000mg — PureTech Pharma",
    "alpha amp 3000mg": "Alpha AMP 3000mg — PureTech Pharma",
    "alpha amp": "Alpha AMP 3000mg — PureTech Pharma",

    # OZN / Optimize Nutrition
    "adrenaline rush": "Adrenaline Rush Super Dose Pre-Workout 250gm — OZN Optimize Nutrition",
    "adrenaline rush pre-workout": "Adrenaline Rush Super Dose Pre-Workout 250gm — OZN Optimize Nutrition",

    # ABSN
    "absn whey": "ABSN Whey Pro Concentrate",
    "absn whey pro": "ABSN Whey Pro Concentrate",
    "absn whey pro concentrate": "ABSN Whey Pro Concentrate",

    # Vanquiish Nutrition
    "pump inject - vanquiish": "Pump Inject — Vanquish Nutrition",
    "pump inject": "Pump Inject — Vanquish Nutrition",
    "vanquiish pump inject": "Pump Inject — Vanquish Nutrition",
    "vanquiish": "Pump Inject — Vanquish Nutrition",
}


class SKUResolver:
    """Resolves noisy customer product tokens into canonical Zoho item names."""

    @classmethod
    def canonicalize(cls, raw_name: str) -> Optional[str]:
        """Returns canonical item name if a deterministic alias match is found."""
        if not raw_name:
            return None

        # Clean noise: punctuation, complimentary tags, extra whitespace
        cleaned = re.sub(r"[\t\r\n\-\_\(\)]", " ", raw_name.lower())
        cleaned = re.sub(r"\b(?:complimentary|complementary|free)\b", " ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if not cleaned:
            return None

        # 1. Exact match in canonical table
        if cleaned in CANONICAL_SKU_MAP:
            return CANONICAL_SKU_MAP[cleaned]

        # 2. Token match: Check if key is a word-bounded alias or substantial substring
        if len(cleaned) >= 3:
            for alias, canonical in CANONICAL_SKU_MAP.items():
                if re.search(rf"\b{re.escape(alias)}\b", cleaned) or cleaned in alias:
                    return canonical

        return None

    @classmethod
    def resolve_zoho_item(
        cls,
        raw_name: str,
        catalog_path: Optional[Path] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Resolves raw item name to (zoho_item_id, canonical_name) via alias map & Zoho catalog."""
        if not raw_name:
            return (None, None)

        cat_file = catalog_path or DEFAULT_ZOHO_CATALOG_PATH
        items_by_lower: Dict[str, Dict] = {}
        if cat_file.exists():
            try:
                data = json.loads(cat_file.read_text(encoding="utf-8"))
                for it in data.get("items", []):
                    nm = str(it.get("name", "")).strip()
                    if nm:
                        items_by_lower[nm.lower()] = it
            except Exception:
                items_by_lower = {}

        canonical = cls.canonicalize(raw_name)
        target_name = canonical or raw_name.strip()
        zoho_alias = {
            "naprophen 250mg": "Naprophen — MIRACALUS",
        }.get(target_name.lower(), target_name)

        # 1. Exact match in Zoho catalog
        hit = items_by_lower.get(zoho_alias.lower())
        if hit:
            return (str(hit["item_id"]), str(hit["name"]))

        # 2. If canonicalized to a known alias name, check prefix/contains in Zoho catalog
        if canonical:
            for nm_lower, it in items_by_lower.items():
                if zoho_alias.lower() in nm_lower:
                    return (str(it["item_id"]), str(it["name"]))

        return (None, None)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="SKU Resolver")
    parser.add_argument("--name", type=str, help="Raw product name to canonicalize")
    args = parser.parse_args()
    if args.name:
        print(SKUResolver.canonicalize(args.name))
