#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/zoho_reconciler.py
Deterministic Zoho Books Invoice Reconciler and GST/HSN Tax Split Auditor.
Validates line-item math (qty * rate == amount), courier charges, SKU canonicalization,
and Indian GST statutory splits (intra-state Delhi 07: CGST+SGST vs inter-state: IGST).
"""

from __future__ import annotations

from decimal import Decimal
import json
import logging
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple, Union

from base.trace import traced
from services.vqlake.models import (
    OrderLineItemRecord,
    WhatsAppOrderRecord,
    ZohoInvoice,
    ZohoInvoiceItem,
)
from services.vqlake.pincode_resolver import PincodeResolver
from services.vqlake.sku_resolver import SKUResolver
from util.currency import clean_currency_to_decimal, verify_line_item

logger = logging.getLogger("vqlake.zoho_reconciler")

SELLER_HOME_STATE_CODE = "07"  # Delhi


def _paisa(val: Any) -> int:
    """Converts a Decimal/float/string/int amount to integer paisa without float precision loss."""
    if val is None:
        return 0
    if isinstance(val, int):
        return val
    d = clean_currency_to_decimal(val)
    return int(d * 100)


class ZohoReconciler:
    """Deterministic Zoho invoice reconciler and GST tax split verifier."""

    def __init__(self, invoices_source: Union[str, Path, Dict[str, Any], List[Dict[str, Any]]]):
        if isinstance(invoices_source, (str, Path)):
            with open(invoices_source, "r", encoding="utf-8") as f:
                self.raw_data = json.load(f)
        elif isinstance(invoices_source, dict):
            self.raw_data = invoices_source
        elif isinstance(invoices_source, list):
            self.raw_data = {"invoices": invoices_source}
        else:
            self.raw_data = {"invoices": []}
        self.duplicate_invoices_skipped: int = 0

    def _deduplicated_raw_invoices(self) -> List[Dict[str, Any]]:
        """Returns unique raw invoice dicts preserving first-seen order by invoice_id/invoice_number."""
        unique: List[Dict[str, Any]] = []
        seen_keys: set[str] = set()
        skipped = 0
        for raw in self.raw_data.get("invoices", []):
            key = str(raw.get("invoice_id") or raw.get("invoice_number") or "").strip().lower()
            if key and key in seen_keys:
                skipped += 1
                continue
            if key:
                seen_keys.add(key)
            unique.append(raw)
        self.duplicate_invoices_skipped = skipped
        return unique

    def parse_invoices(self) -> List[ZohoInvoice]:
        """Parses and validates unique Zoho invoices using strict Pydantic models & line item checks."""
        invoices: List[ZohoInvoice] = []
        for raw in self._deduplicated_raw_invoices():
            line_items: List[ZohoInvoiceItem] = []
            for item in raw.get("line_items", []):
                # Verify line item mathematical invariant: qty * rate == amount
                if not verify_line_item(item["quantity"], item["rate"], item["amount"]):
                    raise ValueError(f"Line item math verification failed for invoice {raw.get('invoice_id')}: {item}")
                line_items.append(ZohoInvoiceItem(**item))

            inv = ZohoInvoice(
                invoice_id=raw["invoice_id"],
                invoice_number=raw["invoice_number"],
                customer_name=raw["customer_name"],
                total=clean_currency_to_decimal(raw["total"]),
                balance=clean_currency_to_decimal(raw["balance"]),
                status=raw["status"],
                line_items=line_items,
            )
            invoices.append(inv)
        return invoices

    @traced("vqlake.zoho_reconciler.reconcile_totals")
    def reconcile_totals(self) -> Dict[str, Any]:
        """Reconciles total invoiced amount vs total balance outstanding idempotently."""
        t0 = time.monotonic_ns()
        invoices = self.parse_invoices()
        total_invoiced_paisa = 0
        total_balance_paisa = 0

        for inv in invoices:
            total_invoiced_paisa += _paisa(inv.total)
            total_balance_paisa += _paisa(inv.balance)

        _dur_ms = (time.monotonic_ns() - t0) / 1_000_000.0
        return {
            "invoice_count": len(invoices),
            "duplicate_invoices_skipped": self.duplicate_invoices_skipped,
            "total_invoiced_paisa": total_invoiced_paisa,
            "total_balance_paisa": total_balance_paisa,
            "fully_paid_count": sum(1 for inv in invoices if inv.status.lower() in ("paid", "closed")),
            "reconciliation_time_ms": _dur_ms,
        }

    @traced("vqlake.zoho_reconciler.verify_forensic_invariants")
    def verify_forensic_invariants(self) -> Dict[str, Any]:
        """Validates mathematical, GST, balance, and golden forensic_assertions invariants."""
        discrepancies: List[str] = []
        raw_invoices = self._deduplicated_raw_invoices()
        parsed = self.parse_invoices()
        summary = self.reconcile_totals()

        for raw, inv in zip(raw_invoices, parsed):
            inv_label = inv.invoice_id
            total_paisa = _paisa(inv.total)
            balance_paisa = _paisa(inv.balance)

            if balance_paisa > total_paisa:
                discrepancies.append(
                    f"BALANCE_EXCEEDS_TOTAL: {inv_label} balance ({balance_paisa}) > total ({total_paisa})"
                )
            if inv.status.lower() in ("paid", "closed") and balance_paisa != 0:
                discrepancies.append(
                    f"PAID_STATUS_NONZERO_BALANCE: {inv_label} status={inv.status} has balance={balance_paisa}"
                )

            raw_items = raw.get("line_items", [])
            items_sum_paisa = sum(_paisa(it.get("amount", 0)) for it in raw_items)
            cgst_paisa = _paisa(raw.get("cgst_amount", 0))
            sgst_paisa = _paisa(raw.get("sgst_amount", 0))
            igst_paisa = _paisa(raw.get("igst_amount", 0))
            total_tax_paisa = cgst_paisa + sgst_paisa + igst_paisa
            has_tax_line = any("gst" in str(it.get("name", "")).lower() for it in raw_items)
            expected_total = items_sum_paisa + (0 if has_tax_line else total_tax_paisa)

            if total_paisa != expected_total:
                discrepancies.append(
                    f"TOTAL_DRIFT: {inv_label} total ({total_paisa}) != expected ({expected_total})"
                )

            pos = str(raw.get("place_of_supply") or "").strip()
            if pos and total_tax_paisa > 0:
                if pos == SELLER_HOME_STATE_CODE:
                    if igst_paisa != 0 or cgst_paisa != sgst_paisa or (cgst_paisa + sgst_paisa) == 0:
                        discrepancies.append(
                            f"GST_SPLIT_INVALID: {inv_label} intra-state ({pos}) invalid CGST={cgst_paisa}, SGST={sgst_paisa}, IGST={igst_paisa}"
                        )
                else:
                    if cgst_paisa != 0 or sgst_paisa != 0 or igst_paisa <= 0:
                        discrepancies.append(
                            f"GST_SPLIT_INVALID: {inv_label} inter-state ({pos}) invalid CGST={cgst_paisa}, SGST={sgst_paisa}, IGST={igst_paisa}"
                        )

        assertions = self.raw_data.get("forensic_assertions")
        if isinstance(assertions, dict):
            for key in ("invoice_count", "total_invoiced_paisa", "total_balance_paisa", "fully_paid_count"):
                if key in assertions and summary.get(key) != assertions[key]:
                    discrepancies.append(
                        f"FORENSIC_ASSERTION_MISMATCH: {key} expected={assertions[key]} got={summary.get(key)}"
                    )

        return {
            "passed": len(discrepancies) == 0,
            "discrepancies": discrepancies,
            "invoice_count": summary["invoice_count"],
            "total_invoiced_paisa": summary["total_invoiced_paisa"],
            "total_balance_paisa": summary["total_balance_paisa"],
            "fully_paid_count": summary["fully_paid_count"],
            "duplicate_invoices_skipped": summary["duplicate_invoices_skipped"],
        }

    @classmethod
    @traced("vqlake.zoho_reconciler.verify_gst_tax_splits")
    def verify_gst_tax_splits(
        cls,
        invoice: Dict[str, Any],
        order: WhatsAppOrderRecord,
    ) -> List[str]:
        """Verifies Indian GST statutory tax split rules and line-item math.

        Enforces exact Decimal/paisa math (zero float()):
        1. Resolve customer place-of-supply state code via PincodeResolver.resolve(order.pincode).
        2. Enforce statutory GST split against Delhi (07):
           - Intra-state (state_code == '07'): igst == 0 AND cgst == sgst AND (cgst + sgst) > 0 (if taxable).
           - Inter-state (state_code != '07'): cgst == 0 AND sgst == 0 AND igst > 0 (if taxable).
        3. Line item SKU canonicalization (SKUResolver.canonicalize) and line item math:
           qty * rate_paisa == amount_paisa.
        4. Sum of line items + courier charge (courier_amount_paisa) matches total_invoiced_paisa
           within 0 paisa drift.

        Returns:
            list[str] discrepancies. Empty list means passed verification.
        """
        t0 = time.monotonic_ns()
        discrepancies: List[str] = []

        # 1. Resolve customer place-of-supply state code
        pincode_resolution = PincodeResolver.resolve(
            pincode=order.pincode,
            text=order.address or order.raw_text,
        )
        dest_state_code = pincode_resolution.get("state_code", "")
        dest_state_name = pincode_resolution.get("state", "Unknown")

        if not dest_state_code:
            discrepancies.append(
                f"UNRESOLVED_PLACE_OF_SUPPLY: Cannot resolve GST state code for order {order.order_id} (pincode: {order.pincode})"
            )

        # Extract invoice tax totals in paisa
        cgst_paisa = _paisa(invoice.get("cgst_amount", invoice.get("cgst_paisa", invoice.get("cgst", 0))))
        sgst_paisa = _paisa(invoice.get("sgst_amount", invoice.get("sgst_paisa", invoice.get("sgst", 0))))
        igst_paisa = _paisa(invoice.get("igst_amount", invoice.get("igst_paisa", invoice.get("igst", 0))))

        # Total tax paisa
        total_tax_paisa = cgst_paisa + sgst_paisa + igst_paisa
        is_taxable = total_tax_paisa > 0

        # 2. Enforce statutory GST split rules
        if dest_state_code == SELLER_HOME_STATE_CODE:
            # Intra-State: Delhi (07)
            if igst_paisa > 0:
                discrepancies.append(
                    f"INVALID_TAX_SPLIT: Intra-state order ({dest_state_code} {dest_state_name}) has IGST ({igst_paisa} paisa). Expected CGST + SGST only."
                )
            if cgst_paisa != sgst_paisa:
                discrepancies.append(
                    f"CGST_SGST_IMBALANCE: CGST ({cgst_paisa} paisa) != SGST ({sgst_paisa} paisa) on intra-state invoice."
                )
            if is_taxable and (cgst_paisa + sgst_paisa) == 0:
                discrepancies.append(
                    f"MISSING_INTRA_STATE_TAX: Taxable intra-state invoice has zero CGST+SGST."
                )
        elif dest_state_code:
            # Inter-State: Non-Delhi (!= 07)
            if cgst_paisa > 0 or sgst_paisa > 0:
                discrepancies.append(
                    f"INVALID_TAX_SPLIT: Inter-state order ({dest_state_code} {dest_state_name}) has CGST ({cgst_paisa}) / SGST ({sgst_paisa}). Expected IGST only."
                )
            if is_taxable and igst_paisa == 0:
                discrepancies.append(
                    f"MISSING_INTER_STATE_TAX: Taxable inter-state invoice has zero IGST."
                )

        # 3. Line-item validation and SKU canonicalization
        raw_line_items = invoice.get("line_items", [])
        computed_items_total_paisa = 0

        for idx, item in enumerate(raw_line_items, 1):
            name = str(item.get("name") or item.get("item_name") or "").strip()
            qty = int(item.get("quantity") or item.get("qty") or 0)
            rate_paisa = _paisa(item.get("rate", item.get("rate_paisa", 0)))
            amount_paisa = _paisa(item.get("amount", item.get("amount_paisa", 0)))

            # Check SKU canonicalization
            canonical_name = SKUResolver.canonicalize(name)
            # If not shipping/courier charge and not already canonical
            if "courier" not in name.lower() and "shipping" not in name.lower():
                if not canonical_name and not SKUResolver.canonicalize(name.lower()):
                    logger.debug("Item '%s' has no catalog canonical alias", name)

            # Mathematical invariant: qty * rate_paisa == amount_paisa
            expected_line_amount = qty * rate_paisa
            if amount_paisa != expected_line_amount:
                discrepancies.append(
                    f"LINE_ITEM_MATH_MISMATCH: Line {idx} '{name}': qty ({qty}) * rate ({rate_paisa} paisa) = {expected_line_amount} != claimed amount ({amount_paisa} paisa)"
                )
            computed_items_total_paisa += amount_paisa

        # 4. Total invoiced amount verification
        # invoice total: total_invoiced_paisa
        total_invoiced_paisa = _paisa(invoice.get("total", invoice.get("total_paisa", invoice.get("total_amount_paisa", 0))))
        courier_paisa = _paisa(invoice.get("shipping_charge", invoice.get("courier_amount_paisa", order.courier_amount_paisa or 0)))

        # Expected total = computed items total (if courier not inside line items, add courier; if taxes not inside line items, add taxes)
        # Check whether courier is already in line items
        has_courier_line = any(
            "courier" in str(it.get("name", "")).lower() or "shipping" in str(it.get("name", "")).lower()
            for it in raw_line_items
        )
        has_tax_line = any("gst" in str(it.get("name", "")).lower() for it in raw_line_items)

        expected_total = computed_items_total_paisa
        if not has_courier_line and courier_paisa > 0:
            expected_total += courier_paisa
        if not has_tax_line and total_tax_paisa > 0:
            expected_total += total_tax_paisa

        drift_paisa = abs(total_invoiced_paisa - expected_total)
        if total_invoiced_paisa > 0 and drift_paisa != 0:
            discrepancies.append(
                f"TOTAL_INVOICE_DRIFT: Invoiced total ({total_invoiced_paisa} paisa) != expected total ({expected_total} paisa), drift: {drift_paisa} paisa"
            )

        _dur_ms = (time.monotonic_ns() - t0) / 1_000_000.0
        logger.info(
            "ZohoReconciler verified GST tax splits for order %s in %.2fms (%d discrepancies)",
            order.order_id,
            _dur_ms,
            len(discrepancies),
        )
        return discrepancies
