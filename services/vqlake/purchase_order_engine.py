#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/purchase_order_engine.py
Autonomous Purchase Order, Vendor Bill OCR, 3-Way Slack Verification, and Vendor Payment Reconciler.
Enforces integer paisa math, Zoho SKU alias resolution, fail-closed discrepancy holds,
duplicate UTR rejection, and bank debit reconciliation.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.request

from pydantic import BaseModel, Field, field_validator

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from base.trace import traced
from services.vqlake.circuit_breaker import (
    CircuitOpenError,
    slack_circuit_breaker,
    zoho_circuit_breaker,
)
from services.vqlake.sku_resolver import DEFAULT_ZOHO_CATALOG_PATH, SKUResolver
from services.vqlake.ssot_store import SSOTStore
from services.vqlake.vision_ocr import (
    UPIPaymentExtractor,
    VisionOCREngine,
    mask_utr,
)
from util.currency import clean_currency_to_decimal

logger = logging.getLogger("vqlake.purchase_order_engine")

MAX_RETRIES = 2
DEFAULT_ORG_ID = "60080222917"
DEFAULT_SLACK_CHANNEL = "C0AD21EQZQB"


def _to_paisa(val: Any) -> int:
    """Converts rupee string/int/Decimal to exact integer paisa without float arithmetic."""
    if isinstance(val, int) and not isinstance(val, bool):
        # Caller passes rupee amount via rate_rupees or paisa via rate_paisa
        dec = Decimal(val)
    else:
        dec = clean_currency_to_decimal(val)
    paisa = int((dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return paisa


def _paisa_to_rupee_str(paisa: int) -> str:
    """Converts integer paisa to 2-decimal rupee string."""
    return str((Decimal(paisa) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _sha256_file(path: Path) -> str:
    """Computes deterministic SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    if path.exists() and path.is_file():
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    return h.hexdigest()


class POLineItem(BaseModel):
    """Canonical Purchase Order line item in integer paisa."""

    raw_name: str = Field(..., min_length=1)
    canonical_name: str = Field(..., min_length=1)
    zoho_item_id: str = Field(..., min_length=1)
    quantity: int = Field(..., gt=0)
    rate_paisa: int = Field(..., gt=0)
    amount_paisa: int = Field(..., gt=0)
    received_quantity: int = Field(default=0, ge=0)

    @field_validator("amount_paisa")
    @classmethod
    def validate_line_math(cls, v: int, info) -> int:
        data = info.data
        if "quantity" in data and "rate_paisa" in data:
            expected = int(data["quantity"]) * int(data["rate_paisa"])
            if v != expected:
                raise ValueError(f"PO line item math mismatch: {data['quantity']} * {data['rate_paisa']} != {v}")
        return v


class PurchaseOrderRecord(BaseModel):
    """Canonical SQLite SSOT Purchase Order record."""

    po_id: str = Field(..., min_length=1)
    vendor_id: str = Field(..., min_length=1)
    vendor_name: str = Field(..., min_length=1)
    zoho_po_id: Optional[str] = None
    zoho_po_number: Optional[str] = None
    zoho_order_id: Optional[str] = None
    bill_id: Optional[str] = None
    bill_number: Optional[str] = None
    total_amount_paisa: int = Field(..., gt=0)
    status: str = Field(default="DRAFT")
    slack_ts: Optional[str] = None
    slack_channel: Optional[str] = None
    source: str = Field(default="MANUAL")
    notes: Optional[str] = None
    line_items: List[POLineItem] = Field(..., min_length=1)


class POActionResult(BaseModel):
    """Deterministic 0/1 binary result for PurchaseOrderEngine actions."""

    exit_code: int = Field(..., ge=0, le=1)
    status: str = Field(..., min_length=1)
    po_id: Optional[str] = None
    zoho_po_id: Optional[str] = None
    zoho_order_id: Optional[str] = None
    bill_id: Optional[str] = None
    zoho_payment_id: Optional[str] = None
    matched_bank_tx_id: Optional[str] = None
    ledger_category: Optional[str] = None
    discrepancy_details: List[str] = Field(default_factory=list)
    unmapped_items: List[str] = Field(default_factory=list)
    reason: str = Field(default="OK")


def _default_slack_poster(
    channel: str,
    thread_ts: Optional[str],
    text: str,
    blocks: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """Posts a Slack message/thread update via slack_circuit_breaker."""
    token = (
        os.environ.get("RANCHO_SLACK_BOT_TOKEN")
        or os.environ.get("SLACK_BOT_TOKEN")
        or os.environ.get("META_SCUBA_SLACK_BOT_TOKEN")
        or ""
    )
    if not token or not channel:
        return False
    payload: Dict[str, Any] = {"channel": channel, "text": text}
    if thread_ts:
        payload["thread_ts"] = thread_ts
    if blocks:
        payload["blocks"] = blocks
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
    )
    try:
        def _send() -> bool:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                return bool(res.get("ok"))

        return slack_circuit_breaker.execute(_send)
    except Exception as exc:
        logger.warning("PO Slack notification failed: %s", exc)
        return False


def _execute_with_retry(
    breaker,
    fn: Callable[[], Dict[str, Any]],
    *,
    op_name: str,
) -> Dict[str, Any]:
    """Executes an outbound operation with bounded MAX_RETRIES=2 and circuit breaker."""
    last_exc: Optional[Exception] = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            return breaker.execute(fn)
        except CircuitOpenError:
            raise
        except Exception as exc:
            last_exc = exc
            logger.warning("%s attempt %d/%d failed: %s", op_name, attempt + 1, MAX_RETRIES + 1, exc)
    assert last_exc is not None
    raise last_exc


class VendorBillOCRParser:
    """Parses Apple Vision OCR lines from vendor bills into structured PO data."""

    VENDOR_RX = re.compile(r"(?:Vendor|Supplier|From|M/s)\s*[:\-]\s*(.+)", re.IGNORECASE)
    BILL_NO_RX = re.compile(r"(?:Bill\s*No|Invoice\s*No|Inv\s*No|Bill\s*#)\s*[:\-]?\s*([A-Za-z0-9\-_/]+)", re.IGNORECASE)
    LINE_ITEM_RX = re.compile(
        r"^(.+?)\s+[xX\*]\s*(\d+)\s*[@]\s*(?:Rs\.?|₹)?\s*([0-9]+(?:,[0-9]+)*(?:\.[0-9]{1,2})?)\s*=\s*(?:Rs\.?|₹)?\s*([0-9]+(?:,[0-9]+)*(?:\.[0-9]{1,2})?)$"
    )
    ALT_LINE_RX = re.compile(
        r"^(.+?)\s+(\d+)\s+(?:pcs?|nos?|units?)?\s*(?:Rs\.?|₹)?\s*([0-9]+(?:,[0-9]+)*(?:\.[0-9]{1,2})?)\s+(?:Rs\.?|₹)?\s*([0-9]+(?:,[0-9]+)*(?:\.[0-9]{1,2})?)$",
        re.IGNORECASE,
    )
    TOTAL_RX = re.compile(
        r"(?:Grand\s*Total|Total\s*Amount|Net\s*Payable|Total)\s*[:\-]?\s*(?:Rs\.?|₹)?\s*([0-9]+(?:,[0-9]+)*(?:\.[0-9]{1,2})?)",
        re.IGNORECASE,
    )

    @classmethod
    def parse_bill_lines(cls, lines: List[str]) -> Dict[str, Any]:
        """Extracts vendor_name, bill_number, line_items, and total_amount_paisa."""
        vendor_name = ""
        bill_number = ""
        items: List[Dict[str, Any]] = []
        claimed_total_paisa = 0

        for raw_line in lines:
            line = (raw_line or "").strip()
            if not line:
                continue

            if not vendor_name:
                m_v = cls.VENDOR_RX.search(line)
                if m_v:
                    vendor_name = m_v.group(1).strip()
                    continue

            if not bill_number:
                m_b = cls.BILL_NO_RX.search(line)
                if m_b:
                    bill_number = m_b.group(1).strip()
                    continue

            m_li = cls.LINE_ITEM_RX.match(line) or cls.ALT_LINE_RX.match(line)
            if m_li:
                name = m_li.group(1).strip()
                qty = int(m_li.group(2))
                rate_paisa = _to_paisa(m_li.group(3))
                amt_paisa = _to_paisa(m_li.group(4))
                if qty > 0 and rate_paisa > 0:
                    items.append(
                        {
                            "raw_name": name,
                            "quantity": qty,
                            "rate_paisa": rate_paisa,
                            "amount_paisa": amt_paisa,
                        }
                    )
                continue

            m_tot = cls.TOTAL_RX.search(line)
            if m_tot:
                claimed_total_paisa = _to_paisa(m_tot.group(1))

        return {
            "vendor_name": vendor_name or "Unknown Vendor",
            "bill_number": bill_number or "BILL-OCR-AUTO",
            "items": items,
            "claimed_total_paisa": claimed_total_paisa,
        }


class PurchaseOrderEngine:
    """Orchestrates PO creation/autofill, SKU alias resolution, OCR bill ingestion, 3-way match, and bill payments."""

    def __init__(
        self,
        store: SSOTStore,
        catalog_path: Optional[Path] = None,
        zoho_po_creator: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        zoho_po_converter: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
        zoho_bill_payment_creator: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        slack_poster: Optional[Callable[..., bool]] = None,
        ocr_engine: Optional[Callable[[str | Path], List[str]]] = None,
        organization_id: str = DEFAULT_ORG_ID,
        slack_channel: str = DEFAULT_SLACK_CHANNEL,
    ) -> None:
        self.store = store
        self.catalog_path = catalog_path or DEFAULT_ZOHO_CATALOG_PATH
        self.zoho_po_creator = zoho_po_creator
        self.zoho_po_converter = zoho_po_converter
        self.zoho_bill_payment_creator = zoho_bill_payment_creator
        self.slack_poster = slack_poster or _default_slack_poster
        self.ocr_engine = ocr_engine or VisionOCREngine.recognize_text
        self.organization_id = organization_id
        self.slack_channel = slack_channel

    @traced("vqlake.purchase_order_engine.resolve_sku")
    def resolve_sku(
        self,
        raw_name: str,
        vendor_id: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Resolves raw item name via SQLite zoho_item_aliases first, then SKUResolver."""
        alias_hit = self.store.get_zoho_item_alias(raw_name, vendor_id=vendor_id)
        if alias_hit:
            return alias_hit
        return SKUResolver.resolve_zoho_item(raw_name, catalog_path=self.catalog_path)

    def _build_resolved_line_items(
        self,
        raw_items: List[Dict[str, Any]],
        vendor_id: str,
    ) -> Tuple[List[POLineItem], List[str], List[str]]:
        """Resolves SKUs and validates integer paisa line math."""
        resolved: List[POLineItem] = []
        unmapped: List[str] = []
        math_errors: List[str] = []

        for item in raw_items:
            raw_name = str(item.get("raw_name") or item.get("name") or "").strip()
            if not raw_name:
                unmapped.append("<EMPTY_ITEM>")
                continue

            item_id, canonical = self.resolve_sku(raw_name, vendor_id=vendor_id)
            if not item_id or not canonical:
                unmapped.append(raw_name)
                continue

            qty = int(item.get("quantity") or 0)
            if "rate_paisa" in item and item["rate_paisa"] is not None:
                rate_paisa = int(item["rate_paisa"])
            elif "rate_rupees" in item and item["rate_rupees"] is not None:
                rate_paisa = _to_paisa(item["rate_rupees"])
            else:
                rate_paisa = _to_paisa(item.get("rate", "0"))

            if "amount_paisa" in item and item["amount_paisa"] is not None:
                amount_paisa = int(item["amount_paisa"])
            else:
                amount_paisa = qty * rate_paisa

            if qty <= 0 or rate_paisa <= 0 or amount_paisa != qty * rate_paisa:
                math_errors.append(
                    f"Line math mismatch for {raw_name}: qty={qty}, rate_paisa={rate_paisa}, amount_paisa={amount_paisa}"
                )
                continue

            resolved.append(
                POLineItem(
                    raw_name=raw_name,
                    canonical_name=canonical,
                    zoho_item_id=item_id,
                    quantity=qty,
                    rate_paisa=rate_paisa,
                    amount_paisa=amount_paisa,
                    received_quantity=int(item.get("received_quantity", 0)),
                )
            )

        return resolved, unmapped, math_errors

    @traced("vqlake.purchase_order_engine.create_purchase_order")
    def create_purchase_order(
        self,
        vendor_id: str,
        vendor_name: str,
        items: Optional[List[Dict[str, Any]]] = None,
        auto_fill: bool = True,
        po_id: Optional[str] = None,
        source: str = "MANUAL",
        sync_zoho: bool = False,
        notes: Optional[str] = None,
    ) -> POActionResult:
        """Creates a Purchase Order, auto-filling repeated vendor items when requested."""
        effective_po_id = po_id or f"PO-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{hashlib.sha256(f'{vendor_id}:{datetime.now(timezone.utc).isoformat()}'.encode()).hexdigest()[:8].upper()}"

        raw_items = list(items or [])
        if not raw_items and auto_fill:
            prev_po = self.store.get_latest_vendor_purchase_order(vendor_id=vendor_id, vendor_name=vendor_name)
            if not prev_po or not prev_po.get("line_items"):
                return POActionResult(
                    exit_code=1,
                    status="NO_PRIOR_PO",
                    po_id=effective_po_id,
                    reason="No prior purchase order found to auto-fill line items",
                )
            raw_items = [
                {
                    "raw_name": li["raw_name"],
                    "quantity": li["quantity"],
                    "rate_paisa": li["rate_paisa"],
                    "amount_paisa": li["amount_paisa"],
                }
                for li in prev_po["line_items"]
            ]

        if not raw_items:
            return POActionResult(
                exit_code=1,
                status="EMPTY_LINE_ITEMS",
                po_id=effective_po_id,
                reason="No line items supplied for purchase order",
            )

        resolved_lines, unmapped, math_errors = self._build_resolved_line_items(raw_items, vendor_id=vendor_id)
        if unmapped:
            logger.warning("PO %s fail-closed: unmapped items %s", effective_po_id, unmapped)
            return POActionResult(
                exit_code=1,
                status="HELD_UNMAPPED_ITEM",
                po_id=effective_po_id,
                unmapped_items=unmapped,
                reason=f"Unmapped Zoho item alias(es): {', '.join(unmapped)}",
            )

        if math_errors:
            return POActionResult(
                exit_code=1,
                status="DISCREPANCY_HOLD",
                po_id=effective_po_id,
                discrepancy_details=math_errors,
                reason="; ".join(math_errors),
            )

        total_amount_paisa = sum(li.amount_paisa for li in resolved_lines)
        po_status = "DRAFT"
        zoho_po_id = None
        zoho_po_number = None

        if sync_zoho and self.zoho_po_creator:
            zoho_payload = {
                "organization_id": self.organization_id,
                "reference_number": effective_po_id,
                "vendor_id": vendor_id,
                "vendor_name": vendor_name,
                "line_items": [
                    {
                        "item_id": li.zoho_item_id,
                        "name": li.canonical_name,
                        "quantity": li.quantity,
                        "rate": _paisa_to_rupee_str(li.rate_paisa),
                    }
                    for li in resolved_lines
                ],
            }
            z_res = _execute_with_retry(
                zoho_circuit_breaker,
                lambda: self.zoho_po_creator(zoho_payload),
                op_name="zoho_po_create",
            )
            zoho_po_id = str(z_res.get("purchaseorder_id") or "")
            zoho_po_number = str(z_res.get("purchaseorder_number") or "")
            if not zoho_po_id:
                return POActionResult(
                    exit_code=1,
                    status="ZOHO_PO_FAILED",
                    po_id=effective_po_id,
                    reason="Zoho PO creation returned empty purchaseorder_id",
                )
            po_status = "SENT"

        po_dict = {
            "po_id": effective_po_id,
            "vendor_id": vendor_id,
            "vendor_name": vendor_name,
            "zoho_po_id": zoho_po_id,
            "zoho_po_number": zoho_po_number,
            "total_amount_paisa": total_amount_paisa,
            "status": po_status,
            "source": source,
            "notes": notes,
            "line_items": [li.model_dump() for li in resolved_lines],
        }
        self.store.save_purchase_order(po_dict)
        self.store.upsert_vendor_profile(
            vendor_id=vendor_id,
            vendor_name=vendor_name,
            last_po_id=effective_po_id,
            increment_po_count=True,
        )

        return POActionResult(
            exit_code=0,
            status=po_status,
            po_id=effective_po_id,
            zoho_po_id=zoho_po_id,
            reason="Purchase order persisted",
        )

    @traced("vqlake.purchase_order_engine.ingest_vendor_bill_image")
    def ingest_vendor_bill_image(
        self,
        image_path: str | Path,
        vendor_id: Optional[str] = None,
        vendor_name: Optional[str] = None,
        auto_convert_to_order: bool = True,
    ) -> POActionResult:
        """Runs Vision OCR on vendor bill image, creates Zoho PO, converts to order, and stores SSOT."""
        path = Path(image_path)
        if not path.exists():
            return POActionResult(exit_code=1, status="MISSING_IMAGE", reason=f"Image not found: {path}")

        lines = self.ocr_engine(path)
        if not lines:
            return POActionResult(exit_code=1, status="OCR_EMPTY", reason="Vision OCR returned zero text lines")

        parsed = VendorBillOCRParser.parse_bill_lines(lines)
        resolved_vendor_name = vendor_name or parsed["vendor_name"]
        resolved_vendor_id = vendor_id or f"VEND_{re.sub(r'[^A-Z0-9]+', '_', resolved_vendor_name.upper()).strip('_')[:24]}"
        bill_number = parsed["bill_number"]
        raw_items = parsed["items"]

        if not raw_items:
            return POActionResult(
                exit_code=1,
                status="OCR_NO_ITEMS",
                reason="No line items parsed from vendor bill OCR",
            )

        resolved_lines, unmapped, math_errors = self._build_resolved_line_items(raw_items, vendor_id=resolved_vendor_id)
        if unmapped:
            return POActionResult(
                exit_code=1,
                status="HELD_UNMAPPED_ITEM",
                unmapped_items=unmapped,
                reason=f"Unmapped SKU(s) in vendor bill OCR: {', '.join(unmapped)}",
            )

        computed_total_paisa = sum(li.amount_paisa for li in resolved_lines)
        claimed_total_paisa = int(parsed.get("claimed_total_paisa") or 0)
        if claimed_total_paisa > 0 and claimed_total_paisa != computed_total_paisa:
            math_errors.append(
                f"Bill OCR total mismatch: sum(lines)={computed_total_paisa} != claimed_total={claimed_total_paisa}"
            )
        if math_errors:
            return POActionResult(
                exit_code=1,
                status="DISCREPANCY_HOLD",
                discrepancy_details=math_errors,
                reason="; ".join(math_errors),
            )

        img_sha = _sha256_file(path)
        po_id = f"PO-OCR-{img_sha[:8].upper()}"
        bill_id = f"BILL-{img_sha[:8].upper()}"

        zoho_po_id = None
        zoho_po_number = None
        zoho_order_id = None
        zoho_bill_id = None
        po_status = "DRAFT"

        if self.zoho_po_creator:
            zoho_payload = {
                "organization_id": self.organization_id,
                "reference_number": po_id,
                "bill_number": bill_number,
                "vendor_id": resolved_vendor_id,
                "vendor_name": resolved_vendor_name,
                "line_items": [
                    {
                        "item_id": li.zoho_item_id,
                        "name": li.canonical_name,
                        "quantity": li.quantity,
                        "rate": _paisa_to_rupee_str(li.rate_paisa),
                    }
                    for li in resolved_lines
                ],
            }
            po_res = _execute_with_retry(
                zoho_circuit_breaker,
                lambda: self.zoho_po_creator(zoho_payload),
                op_name="zoho_po_create_from_ocr",
            )
            zoho_po_id = str(po_res.get("purchaseorder_id") or "")
            zoho_po_number = str(po_res.get("purchaseorder_number") or "")
            po_status = "SENT"

            if auto_convert_to_order and zoho_po_id and self.zoho_po_converter:
                conv_res = _execute_with_retry(
                    zoho_circuit_breaker,
                    lambda: self.zoho_po_converter(zoho_po_id, zoho_payload),
                    op_name="zoho_po_convert_to_order",
                )
                zoho_order_id = str(conv_res.get("salesorder_id") or conv_res.get("order_id") or "")
                zoho_bill_id = str(conv_res.get("bill_id") or "")
                po_status = "CONVERTED_TO_ORDER"

        self.store.save_purchase_order(
            {
                "po_id": po_id,
                "vendor_id": resolved_vendor_id,
                "vendor_name": resolved_vendor_name,
                "zoho_po_id": zoho_po_id,
                "zoho_po_number": zoho_po_number,
                "zoho_order_id": zoho_order_id,
                "bill_id": bill_id,
                "bill_number": bill_number,
                "total_amount_paisa": computed_total_paisa,
                "status": po_status,
                "source": "VISION_OCR",
                "line_items": [li.model_dump() for li in resolved_lines],
            }
        )
        self.store.save_bill_payment(
            {
                "bill_id": bill_id,
                "po_id": po_id,
                "vendor_id": resolved_vendor_id,
                "vendor_name": resolved_vendor_name,
                "bill_number": bill_number,
                "zoho_bill_id": zoho_bill_id,
                "amount_paisa": computed_total_paisa,
                "paid_amount_paisa": 0,
                "status": "BILL_CREATED",
                "source_image_sha256": img_sha,
            }
        )
        self.store.upsert_vendor_profile(
            vendor_id=resolved_vendor_id,
            vendor_name=resolved_vendor_name,
            last_po_id=po_id,
            increment_po_count=True,
        )

        return POActionResult(
            exit_code=0,
            status=po_status,
            po_id=po_id,
            zoho_po_id=zoho_po_id,
            zoho_order_id=zoho_order_id,
            bill_id=bill_id,
            reason="Vendor bill OCR ingested, Zoho PO created and converted",
        )

    @staticmethod
    def build_po_slack_blocks(po: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Builds Slack Block Kit interactive payload with Received vs Pending buttons."""
        po_id = po["po_id"]
        total_inr = _paisa_to_rupee_str(int(po["total_amount_paisa"]))
        items_text = "\n".join(
            f"• {li['canonical_name']} ({li['quantity']}x) = ₹{_paisa_to_rupee_str(int(li['amount_paisa']))}"
            for li in po.get("line_items", [])
        )
        return [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": f"📦 Purchase Order: {po_id}", "emoji": True},
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"*Vendor:* {po['vendor_name']}\n"
                        f"*Total:* ₹{total_inr}\n"
                        f"*Status:* `{po.get('status', 'DRAFT')}`\n\n"
                        f"*Items:*\n{items_text}"
                    ),
                },
            },
            {
                "type": "actions",
                "block_id": f"po_receipt_actions_{po_id}",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "✅ Received", "emoji": True},
                        "style": "primary",
                        "action_id": "po_received",
                        "value": json.dumps({"po_id": po_id, "action": "received"}),
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "⏳ Pending", "emoji": True},
                        "action_id": "po_pending",
                        "value": json.dumps({"po_id": po_id, "action": "pending"}),
                    },
                ],
            },
        ]

    @traced("vqlake.purchase_order_engine.handle_slack_po_callback")
    def handle_slack_po_callback(
        self,
        payload: Dict[str, Any],
        bill_items: Optional[List[Dict[str, Any]]] = None,
        received_items: Optional[List[Dict[str, Any]]] = None,
    ) -> POActionResult:
        """Handles Slack Received vs Pending button callbacks with 3-way match (placed == sent == received)."""
        actions = payload.get("actions") or []
        action_obj = actions[0] if actions else {}
        action_id = str(action_obj.get("action_id") or payload.get("action_id") or "").strip()
        raw_val = action_obj.get("value") or payload.get("value") or "{}"
        try:
            val_data = json.loads(raw_val) if isinstance(raw_val, str) else dict(raw_val)
        except json.JSONDecodeError:
            val_data = {}

        po_id = str(val_data.get("po_id") or payload.get("po_id") or "").strip()
        if not po_id:
            return POActionResult(exit_code=1, status="INVALID_CALLBACK", reason="Missing po_id in Slack callback")

        po = self.store.get_purchase_order(po_id)
        if not po:
            return POActionResult(exit_code=1, status="PO_NOT_FOUND", po_id=po_id, reason=f"PO {po_id} not found")

        channel = (payload.get("channel") or {}).get("id") or po.get("slack_channel") or self.slack_channel
        thread_ts = (payload.get("message") or {}).get("ts") or po.get("slack_ts")

        if action_id == "po_pending":
            self.store.update_purchase_order_status(po_id, "PENDING_RECEIPT")
            return POActionResult(
                exit_code=0,
                status="PENDING_RECEIPT",
                po_id=po_id,
                reason="PO marked PENDING_RECEIPT",
            )

        if action_id != "po_received":
            return POActionResult(
                exit_code=1,
                status="UNKNOWN_ACTION",
                po_id=po_id,
                reason=f"Unsupported Slack action_id: {action_id}",
            )

        # 3-Way Verification: placed == sent == received
        placed_map: Dict[str, Tuple[int, int]] = {}
        for li in po.get("line_items", []):
            key = str(li["canonical_name"]).strip().lower()
            prev_q, prev_a = placed_map.get(key, (0, 0))
            placed_map[key] = (prev_q + int(li["quantity"]), prev_a + int(li["amount_paisa"]))

        discrepancies: List[str] = []

        def _aggregate(items_list: Optional[List[Dict[str, Any]]], label: str) -> Optional[Dict[str, Tuple[int, int]]]:
            if items_list is None:
                return None
            agg: Dict[str, Tuple[int, int]] = {}
            for row in items_list:
                raw_nm = str(row.get("canonical_name") or row.get("name") or row.get("raw_name") or "").strip()
                item_id, canonical = self.resolve_sku(raw_nm, vendor_id=po["vendor_id"])
                key = (canonical or raw_nm).strip().lower()
                qty = int(row.get("quantity") or 0)
                if "amount_paisa" in row and row["amount_paisa"] is not None:
                    amt = int(row["amount_paisa"])
                elif "rate_paisa" in row and row["rate_paisa"] is not None:
                    amt = qty * int(row["rate_paisa"])
                else:
                    amt = _to_paisa(row.get("amount", "0"))
                pq, pa = agg.get(key, (0, 0))
                agg[key] = (pq + qty, pa + amt)
            if not agg:
                discrepancies.append(f"{label} item list is empty")
            return agg

        sent_map = _aggregate(bill_items, "sent_bill")
        recv_map = _aggregate(received_items, "received")

        if recv_map is None:
            discrepancies.append("Missing received items confirmation for 3-way match")

        if sent_map is None:
            linked_bill = self.store.get_bill_payment_by_po(po_id)
            if linked_bill and int(linked_bill["amount_paisa"]) != int(po["total_amount_paisa"]):
                discrepancies.append(
                    f"Bill total mismatch: placed={po['total_amount_paisa']} != bill={linked_bill['amount_paisa']}"
                )
            sent_map = dict(placed_map)

        all_keys = set(placed_map.keys()) | set(sent_map.keys()) | set((recv_map or {}).keys())
        for key in sorted(all_keys):
            p_val = placed_map.get(key, (0, 0))
            s_val = sent_map.get(key, (0, 0))
            r_val = (recv_map or {}).get(key, (0, 0))
            if not (p_val == s_val == r_val):
                discrepancies.append(
                    f"SKU '{key}' mismatch: placed={p_val}, sent={s_val}, received={r_val}"
                )

        if discrepancies:
            self.store.update_purchase_order_status(
                po_id,
                "DISCREPANCY_HOLD",
                notes="; ".join(discrepancies),
            )
            alert_text = (
                f":rotating_light: *PO DISCREPANCY HOLD — {po_id}*\n"
                + "\n".join(f"• {d}" for d in discrepancies)
            )
            self.slack_poster(channel, thread_ts, alert_text)
            return POActionResult(
                exit_code=1,
                status="DISCREPANCY_HOLD",
                po_id=po_id,
                discrepancy_details=discrepancies,
                reason="3-way match failed (placed != sent != received)",
            )

        self.store.update_purchase_order_status(po_id, "RECEIVED_VERIFIED")
        return POActionResult(
            exit_code=0,
            status="RECEIVED_VERIFIED",
            po_id=po_id,
            reason="3-way match verified (placed == sent == received)",
        )

    @traced("vqlake.purchase_order_engine.process_payment_screenshot")
    def process_payment_screenshot(
        self,
        image_path: str | Path,
        po_id: Optional[str] = None,
        bill_id: Optional[str] = None,
        ledger_category: str = "RAW_MATERIAL_INVENTORY",
    ) -> POActionResult:
        """OCRs payment screenshot, rejects duplicate UTR, updates Zoho Bills & Payment, and reconciles bank debit."""
        path = Path(image_path)
        if not path.exists():
            return POActionResult(exit_code=1, status="MISSING_IMAGE", reason=f"Payment image not found: {path}")

        lines = self.ocr_engine(path)
        if not lines:
            return POActionResult(exit_code=1, status="OCR_EMPTY", reason="Vision OCR returned zero lines")

        slip = UPIPaymentExtractor.parse_payment_slip(lines)
        if not slip or not slip.utr or slip.amount_paisa <= 0:
            return POActionResult(
                exit_code=1,
                status="INVALID_PAYMENT_SLIP",
                po_id=po_id,
                reason="Failed to extract valid UTR and integer paisa amount from payment screenshot",
            )

        utr = slip.utr.strip()
        if self.store.has_utr_recorded(utr):
            logger.warning("Duplicate payment screenshot UTR rejected: %s", mask_utr(utr))
            return POActionResult(
                exit_code=1,
                status="REJECTED_DUPLICATE_UTR",
                po_id=po_id,
                bill_id=bill_id,
                reason="DUPLICATE_UTR",
            )

        # Find matching UNMATCHED DEBIT bank transaction
        matched_tx = None
        unmatched_debits = [
            tx
            for tx in self.store.list_bank_transactions(status="UNMATCHED")
            if tx.transaction_type == "DEBIT"
        ]
        utr_matches = [
            tx
            for tx in unmatched_debits
            if utr in (tx.reference_number or "") or utr in (tx.description or "")
        ]
        if len(utr_matches) == 1:
            matched_tx = utr_matches[0]
        elif not utr_matches:
            amt_matches = [tx for tx in unmatched_debits if tx.amount_paisa == slip.amount_paisa]
            if len(amt_matches) == 1:
                matched_tx = amt_matches[0]
            elif len(amt_matches) > 1:
                return POActionResult(
                    exit_code=1,
                    status="AMBIGUOUS_BANK_DEBIT",
                    po_id=po_id,
                    reason="Multiple unmatched DEBIT bank transactions match amount without UTR match",
                )

        if matched_tx is None:
            return POActionResult(
                exit_code=1,
                status="BANK_DEBIT_NOT_FOUND",
                po_id=po_id,
                reason=f"No matching UNMATCHED DEBIT bank transaction found for UTR {mask_utr(utr)}",
            )

        po = self.store.get_purchase_order(po_id) if po_id else None
        vendor_id = po["vendor_id"] if po else "VEND_DIRECT"
        vendor_name = po["vendor_name"] if po else "Direct Vendor"
        resolved_bill_id = bill_id or (po.get("bill_id") if po else None) or f"BILL-{utr[-6:]}"
        bill_number = (po.get("bill_number") if po else None) or f"INV-{utr[-6:]}"

        zoho_payment_id = None
        if self.zoho_bill_payment_creator:
            pay_payload = {
                "organization_id": self.organization_id,
                "vendor_id": vendor_id,
                "bill_id": resolved_bill_id,
                "amount": _paisa_to_rupee_str(slip.amount_paisa),
                "reference_number": utr,
                "payment_mode": slip.upi_app,
                "ledger_category": ledger_category,
            }
            z_pay = _execute_with_retry(
                zoho_circuit_breaker,
                lambda: self.zoho_bill_payment_creator(pay_payload),
                op_name="zoho_bill_payment_create",
            )
            zoho_payment_id = str(z_pay.get("payment_id") or "")
            if not zoho_payment_id:
                return POActionResult(
                    exit_code=1,
                    status="ZOHO_PAYMENT_FAILED",
                    po_id=po_id,
                    reason="Zoho bill payment API returned empty payment_id",
                )

        if not self.store.claim_bank_debit_transaction(matched_tx.transaction_id, resolved_bill_id):
            return POActionResult(
                exit_code=1,
                status="BANK_CLAIM_RACE",
                po_id=po_id,
                reason=f"Bank debit {matched_tx.transaction_id} was claimed concurrently",
            )

        img_sha = _sha256_file(path)
        self.store.save_bill_payment(
            {
                "bill_id": resolved_bill_id,
                "po_id": po_id,
                "vendor_id": vendor_id,
                "vendor_name": vendor_name,
                "bill_number": bill_number,
                "zoho_payment_id": zoho_payment_id,
                "amount_paisa": slip.amount_paisa,
                "paid_amount_paisa": slip.amount_paisa,
                "utr": utr,
                "payment_mode": slip.upi_app,
                "ledger_category": ledger_category,
                "matched_bank_tx_id": matched_tx.transaction_id,
                "status": "PAID_RECONCILED",
                "source_image_sha256": img_sha,
            }
        )
        if po_id:
            self.store.update_purchase_order_status(po_id, "PAID_RECONCILED", bill_id=resolved_bill_id)

        exp_hash = hashlib.sha256(f"PAYMENT_SCREENSHOT:{utr}:{matched_tx.transaction_id}".encode("utf-8")).hexdigest()
        self.store.save_expense_entry(
            {
                "expense_id": f"EXP-{exp_hash[:10].upper()}",
                "source": "PAYMENT_SCREENSHOT",
                "source_hash": exp_hash,
                "vendor_or_merchant": vendor_name,
                "ledger_category": ledger_category,
                "amount_paisa": slip.amount_paisa,
                "utr": utr,
                "expense_date": matched_tx.date,
                "description": f"Bill payment reconciled via UTR {mask_utr(utr)}",
                "po_id": po_id,
                "bill_id": resolved_bill_id,
                "matched_bank_tx_id": matched_tx.transaction_id,
                "status": "RECONCILED",
            }
        )

        return POActionResult(
            exit_code=0,
            status="PAID_RECONCILED",
            po_id=po_id,
            bill_id=resolved_bill_id,
            zoho_payment_id=zoho_payment_id,
            matched_bank_tx_id=matched_tx.transaction_id,
            ledger_category=ledger_category,
            reason="Payment screenshot reconciled with bank debit and Zoho Bills & Payment",
        )
