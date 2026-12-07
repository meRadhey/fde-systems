#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/zoho_invoice_auditor.py
Deterministic FY26-27 Zoho Books Invoice Auditor (2026-04-01 to 2026-11-25).
Detects missing billing_address, zipcode (pincode), and phone across all invoices
and computes deterministic backfill patches from SQLite SSOT & PincodeResolver.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional

from services.vqlake.pincode_resolver import PincodeResolver
from services.vqlake.ssot_store import SSOTStore
from services.vqlake.zoho_invoice_engine import (
    build_canonical_zoho_address,
    format_attention_with_phone,
    strip_pincode_from_address,
)

DEFAULT_INVOICES_CACHE = Path.home() / ".vqlake" / "zoho_invoices_fy2627.json"


def _extract_address_fields(block: Dict[str, Any]) -> Dict[str, str]:
    """Extracts normalized string fields from a Zoho billing/shipping address dict."""
    return {
        "address": str(block.get("address") or "").strip(),
        "street2": str(block.get("street2") or "").strip(),
        "city": str(block.get("city") or "").strip(),
        "state": str(block.get("state") or "").strip(),
        "zip": str(block.get("zip") or block.get("zipcode") or "").strip(),
        "phone": str(block.get("phone") or "").strip(),
        "attention": str(block.get("attention") or "").strip(),
    }


def _is_address_empty(fields: Dict[str, str]) -> bool:
    """Returns True when an address block has no street, city, or pincode content."""
    return not (fields["address"] or fields["zip"] or fields["street2"] or fields["city"])


def _has_duplicate_pincode(address: str, pincode: str) -> bool:
    """Detects whether a 6-digit pincode is embedded inside the street address."""
    if not address:
        return False
    if pincode and strip_pincode_from_address(address, pincode) != address:
        return True
    return len(re.findall(r"\b[1-9]\d{5}\b", address)) > 1


def _missing_attention_phone(attention: str, phone: str) -> bool:
    """Returns True when attention is empty or lacks the phone number."""
    if not attention:
        return True
    if phone:
        return format_attention_with_phone(attention, phone) != attention
    return not bool(re.search(r"\b[6-9]\d{9}\b", attention))


class ZohoInvoiceAuditor:
    """Audits Zoho invoices in a date range for missing address, pincode, and phone."""

    def __init__(self, store: Optional[SSOTStore] = None) -> None:
        self.store = store or SSOTStore()

    def audit_invoices(
        self,
        invoices: List[Dict[str, Any]],
        start_date: str = "2026-04-01",
        end_date: str = "2026-11-25",
    ) -> Dict[str, Any]:
        """Audits invoices within [start_date, end_date] and proposes deterministic backfills."""
        scoped = [
            inv for inv in invoices
            if start_date <= str(inv.get("date") or "") <= end_date
        ]

        missing_address: List[str] = []
        missing_pincode: List[str] = []
        missing_phone: List[str] = []
        duplicate_pincode: List[str] = []
        missing_attention_phone: List[str] = []
        by_status: Dict[str, int] = {}
        backfill_candidates: List[Dict[str, Any]] = []

        for inv in scoped:
            inv_num = str(inv.get("invoice_number") or "")
            status = str(inv.get("status") or "")
            ba_fields = _extract_address_fields(inv.get("billing_address") or {})
            sa_fields = _extract_address_fields(inv.get("shipping_address") or {})
            ba_empty = _is_address_empty(ba_fields)
            sa_empty = _is_address_empty(sa_fields)
            needs_mirror = (ba_empty and not sa_empty) or (sa_empty and not ba_empty)

            addr = ba_fields["address"]
            zp = ba_fields["zip"] or (sa_fields["zip"] if ba_empty else "")
            ph = str(inv.get("phone") or ba_fields["phone"] or sa_fields["phone"] or "").strip()

            has_dup_pin = (
                _has_duplicate_pincode(ba_fields["address"], ba_fields["zip"])
                or _has_duplicate_pincode(sa_fields["address"], sa_fields["zip"])
            )
            primary = sa_fields if (ba_empty and not sa_empty) else ba_fields
            missing_att_phone = _missing_attention_phone(
                primary["attention"], ph or primary["phone"]
            ) or (
                not sa_empty
                and _missing_attention_phone(sa_fields["attention"], ph or sa_fields["phone"])
            )

            if not addr:
                missing_address.append(inv_num)
            if not zp:
                missing_pincode.append(inv_num)
            if not ph:
                missing_phone.append(inv_num)
            if has_dup_pin:
                duplicate_pincode.append(inv_num)
            if missing_att_phone:
                missing_attention_phone.append(inv_num)

            if not addr or not zp or not ph or has_dup_pin or missing_att_phone or needs_mirror:
                by_status[status] = by_status.get(status, 0) + 1
                patch = self._find_backfill(inv, ba_fields, sa_fields, ph)
                if patch:
                    backfill_candidates.append(patch)

        return {
            "start_date": start_date,
            "end_date": end_date,
            "total_audited": len(scoped),
            "missing_address_count": len(missing_address),
            "missing_pincode_count": len(missing_pincode),
            "missing_phone_count": len(missing_phone),
            "duplicate_pincode_count": len(duplicate_pincode),
            "missing_attention_phone_count": len(missing_attention_phone),
            "any_missing_by_status": by_status,
            "backfill_candidates_count": len(backfill_candidates),
            "backfill_candidates": backfill_candidates,
        }

    def _resolve_block(
        self,
        src: Dict[str, str],
        fallback_zip: str,
        fallback_state: str,
        fallback_phone: str,
        fallback_city: str = "",
    ) -> Dict[str, str]:
        """Resolves pincode/state and builds a canonical Zoho address dict."""
        raw_addr = src["address"]
        raw_zip = src["zip"] or fallback_zip
        resolved = PincodeResolver.resolve(pincode=raw_zip or None, text=raw_addr or None)
        new_zip = str(resolved.get("pincode") or raw_zip or "").strip()
        res_state = str(resolved.get("state") or "").strip()
        if res_state == "Unknown":
            res_state = ""
        new_state = res_state or src["state"] or fallback_state or ""
        return build_canonical_zoho_address(
            address=raw_addr,
            pincode=new_zip,
            state=new_state,
            phone=src["phone"] or fallback_phone,
            street2=src["street2"],
            city=src["city"] or fallback_city,
            existing_attention=src["attention"],
        )

    def _find_backfill(
        self,
        inv: Dict[str, Any],
        ba_fields: Dict[str, str],
        sa_fields: Dict[str, str],
        curr_phone: str,
    ) -> Optional[Dict[str, Any]]:
        """Looks up missing fields from mirrored block, SSOT order/profile, and PincodeResolver."""
        ref = str(inv.get("reference_number") or "").strip()
        cust_name = str(inv.get("customer_name") or "").strip()

        order = self.store.get_order(ref) if ref else None
        profile = self.store.get_customer_profile(
            phone=curr_phone or (order.phone if order else None),
            name=cust_name,
        )

        ba_empty = _is_address_empty(ba_fields)
        sa_empty = _is_address_empty(sa_fields)
        src_ba = dict(sa_fields if (ba_empty and not sa_empty) else ba_fields)
        if not src_ba["address"]:
            src_ba["address"] = str(
                (order.address if order else "")
                or (profile.address if profile else "")
                or ""
            ).strip()

        new_phone = str(
            curr_phone
            or src_ba["phone"]
            or sa_fields["phone"]
            or (order.phone if order else "")
            or (profile.phone if profile else "")
            or ""
        ).strip()
        fallback_zip = str(
            src_ba["zip"]
            or sa_fields["zip"]
            or (order.pincode if order else "")
            or (profile.pincode if profile else "")
            or ""
        ).strip()
        fallback_state = str(profile.state if profile and profile.state else "").strip()
        fallback_city = str(profile.city if profile and profile.city else "").strip()

        canonical_ba = self._resolve_block(
            src_ba,
            fallback_zip=fallback_zip,
            fallback_state=fallback_state,
            fallback_phone=new_phone,
            fallback_city=fallback_city,
        )
        if ba_empty or sa_empty:
            canonical_sa = dict(canonical_ba)
        else:
            canonical_sa = self._resolve_block(
                sa_fields,
                fallback_zip=canonical_ba["zip"],
                fallback_state=canonical_ba["state"],
                fallback_phone=new_phone,
                fallback_city=fallback_city,
            )

        if not (canonical_ba["address"] or canonical_ba["zip"] or canonical_ba["phone"]):
            return None

        raw_ba = inv.get("billing_address") or {}
        raw_sa = inv.get("shipping_address") or {}
        has_legacy_zipcode = "zipcode" in raw_ba or "zipcode" in raw_sa
        changed = (
            ba_empty != sa_empty
            or has_legacy_zipcode
            or canonical_ba["address"] != ba_fields["address"]
            or canonical_ba["zip"] != ba_fields["zip"]
            or canonical_ba["phone"] != ba_fields["phone"]
            or canonical_ba["attention"] != ba_fields["attention"]
            or canonical_sa["address"] != sa_fields["address"]
            or canonical_sa["zip"] != sa_fields["zip"]
            or canonical_sa["phone"] != sa_fields["phone"]
            or canonical_sa["attention"] != sa_fields["attention"]
        )
        if not changed:
            return None

        return {
            "invoice_id": str(inv.get("invoice_id") or ""),
            "invoice_number": str(inv.get("invoice_number") or ""),
            "customer_id": str(inv.get("customer_id") or ""),
            "customer_name": cust_name,
            "status": str(inv.get("status") or ""),
            "address": canonical_ba["address"],
            "zip": canonical_ba["zip"],
            "state": canonical_ba["state"],
            "phone": canonical_ba["phone"],
            "attention": canonical_ba["attention"],
            "billing_address": canonical_ba,
            "shipping_address": canonical_sa,
        }


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description="FY26-27 Zoho Books Invoice Auditor")
    parser.add_argument("--cache", type=Path, default=DEFAULT_INVOICES_CACHE)
    parser.add_argument("--start", type=str, default="2026-04-01")
    parser.add_argument("--end", type=str, default="2026-11-25")
    args = parser.parse_args()

    data = json.loads(args.cache.read_text(encoding="utf-8"))
    report = ZohoInvoiceAuditor().audit_invoices(
        data.get("invoices", []),
        start_date=args.start,
        end_date=args.end,
    )
    summary = {k: v for k, v in report.items() if k != "backfill_candidates"}
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
