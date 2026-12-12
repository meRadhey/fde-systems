#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/expense_ingestor.py
Deterministic iMessage & Email Expense Parser, Categorizer, and Bank Debit Reconciler.
Enforces integer paisa arithmetic, duplicate UTR fail-closed guard, and periodic daemon tick wiring.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import logging
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Sequence

from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from base.trace import traced
from services.vqlake.ssot_store import SSOTStore
from services.vqlake.vision_ocr import mask_utr
from util.currency import clean_currency_to_decimal

logger = logging.getLogger("vqlake.expense_ingestor")

_FOREIGN_CURRENCY_RX = re.compile(r"(?:^|\s)(?:USD|EUR|GBP|CAD|AUD|JPY)(?:\s|$)|[$€£]", re.IGNORECASE)
_AMOUNT_RX = re.compile(
    r"(?:₹|Rs\.?|INR)\s*([0-9]+(?:,[0-9]+)*(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)
_UTR_RX = re.compile(
    r"(?:UTR|Ref\s*No|Reference|Txn\s*Id)[\s\:\.\#\-]*([0-9]{12})\b|\b([0-9]{12})\b",
    re.IGNORECASE,
)

CATEGORY_RULES: List[tuple[str, tuple[str, ...]]] = [
    ("COURIER_LOGISTICS", ("trackon", "dtdc", "delhivery", "bluedart", "courier", "shipping", "freight", "porter")),
    ("MARKETING_ADS", ("meta ads", "facebook ads", "google ads", "instagram", "ad spend", "campaign")),
    ("PACKAGING", ("carton", "corrugated", "bubble wrap", "tape", "pouch", "packaging", "label roll")),
    ("SOFTWARE_SAAS", ("zoho", "aws", "gcp", "google cloud", "slack", "cloudflare", "saas", "subscription")),
    ("UTILITIES_RENT", ("electricity", "rent", "broadband", "fiber", "internet", "warehouse")),
    ("BANK_CHARGES", ("bank charge", "sms charge", "imps fee", "neft fee", "gst fee")),
    ("RAW_MATERIAL_INVENTORY", ("goldbond", "puretech", "raw material", "inventory", "supplier", "pharma", "nutrition")),
]


class ExpenseRecord(BaseModel):
    """Canonical SQLite SSOT expense entry."""

    expense_id: str = Field(..., min_length=1)
    source: str = Field(..., pattern="^(IMESSAGE|EMAIL|PAYMENT_SCREENSHOT|MANUAL)$")
    source_hash: str = Field(..., min_length=16)
    vendor_or_merchant: str = Field(..., min_length=1)
    ledger_category: str = Field(..., min_length=1)
    amount_paisa: int = Field(..., gt=0)
    utr: Optional[str] = None
    expense_date: str = Field(..., min_length=1)
    description: Optional[str] = None
    po_id: Optional[str] = None
    bill_id: Optional[str] = None
    matched_bank_tx_id: Optional[str] = None
    status: str = Field(default="RECORDED")


class ExpenseIngestResult(BaseModel):
    """Deterministic 0/1 binary result for expense ingestion."""

    exit_code: int = Field(..., ge=0, le=1)
    status: str = Field(..., min_length=1)
    expense: Optional[ExpenseRecord] = None
    reason: str = Field(default="OK")


class ExpenseIngestor:
    """Extracts, categorizes, deduplicates, and reconciles iMessage & Email expenses."""

    def __init__(self, store: SSOTStore) -> None:
        self.store = store

    @staticmethod
    def categorize_expense(merchant: str, text: str) -> str:
        """Maps merchant and expense text deterministically to a ledger category."""
        haystack = f"{merchant} {text}".lower()
        for category, keywords in CATEGORY_RULES:
            if any(kw in haystack for kw in keywords):
                return category
        return "OTHER_OPERATING"

    @staticmethod
    def _extract_amount_paisa(text: str) -> int:
        """Extracts INR amount in exact integer paisa; returns 0 on missing/invalid/foreign currency."""
        if not text or _FOREIGN_CURRENCY_RX.search(text):
            return 0
        m = _AMOUNT_RX.search(text)
        if not m:
            return 0
        try:
            dec = clean_currency_to_decimal(m.group(1))
            paisa = int((dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            return paisa if paisa > 0 else 0
        except (InvalidOperation, ValueError):
            return 0

    @staticmethod
    def _extract_utr(text: str) -> Optional[str]:
        """Extracts 12-digit UTR if present."""
        if not text:
            return None
        m = _UTR_RX.search(text)
        if not m:
            return None
        utr = (m.group(1) or m.group(2) or "").strip()
        return utr if len(utr) == 12 and utr.isdigit() else None

    @staticmethod
    def _infer_merchant(sender: str, text: str, subject: str = "") -> str:
        """Infers clean vendor/merchant name from structured clues or sender."""
        combined = f"{subject} {text}".strip()
        for _, keywords in CATEGORY_RULES:
            for kw in keywords:
                if kw in combined.lower():
                    return kw.title()
        clean_sender = re.sub(r"<[^>]+>", "", sender or "").strip()
        return clean_sender or "Unknown Merchant"

    def _ingest_common(
        self,
        *,
        source: str,
        message_id: str,
        sender: str,
        text: str,
        expense_date: str,
        subject: str = "",
    ) -> ExpenseIngestResult:
        combined = f"{subject} {text}".strip()
        amount_paisa = self._extract_amount_paisa(combined)
        if amount_paisa <= 0:
            return ExpenseIngestResult(
                exit_code=1,
                status="INVALID_AMOUNT",
                reason="Missing, zero, or unsupported foreign currency amount",
            )

        utr = self._extract_utr(combined)
        if utr and self.store.has_utr_recorded(utr):
            logger.warning("Expense ingest blocked duplicate UTR %s", mask_utr(utr))
            return ExpenseIngestResult(
                exit_code=1,
                status="REJECTED_DUPLICATE_UTR",
                reason="DUPLICATE_UTR",
            )

        merchant = self._infer_merchant(sender, text, subject=subject)
        category = self.categorize_expense(merchant, combined)
        source_hash = hashlib.sha256(f"{source}:{message_id}:{combined}".encode("utf-8")).hexdigest()
        expense_id = f"EXP-{source_hash[:10].upper()}"

        # Optional deterministic DEBIT bank transaction match
        matched_tx_id = None
        exp_status = "RECORDED"
        unmatched_debits = [
            tx
            for tx in self.store.list_bank_transactions(status="UNMATCHED")
            if tx.transaction_type == "DEBIT"
        ]
        if utr:
            utr_hits = [
                tx
                for tx in unmatched_debits
                if utr in (tx.reference_number or "") or utr in (tx.description or "")
            ]
            if len(utr_hits) == 1 and self.store.claim_bank_debit_transaction(utr_hits[0].transaction_id, expense_id):
                matched_tx_id = utr_hits[0].transaction_id
                exp_status = "RECONCILED"
        else:
            amt_hits = [tx for tx in unmatched_debits if tx.amount_paisa == amount_paisa]
            if len(amt_hits) == 1 and self.store.claim_bank_debit_transaction(amt_hits[0].transaction_id, expense_id):
                matched_tx_id = amt_hits[0].transaction_id
                exp_status = "RECONCILED"

        record = ExpenseRecord(
            expense_id=expense_id,
            source=source,
            source_hash=source_hash,
            vendor_or_merchant=merchant,
            ledger_category=category,
            amount_paisa=amount_paisa,
            utr=utr,
            expense_date=expense_date,
            description=combined[:240],
            matched_bank_tx_id=matched_tx_id,
            status=exp_status,
        )
        self.store.save_expense_entry(record.model_dump())

        return ExpenseIngestResult(
            exit_code=0,
            status=exp_status,
            expense=record,
            reason="Expense extracted and categorized",
        )

    @traced("vqlake.expense_ingestor.parse_imessage_expense")
    def parse_imessage_expense(self, message: Dict[str, Any]) -> ExpenseIngestResult:
        """Extracts and categorizes an expense from an iMessage dict."""
        return self._ingest_common(
            source="IMESSAGE",
            message_id=str(message.get("message_id") or message.get("guid") or "IMSG"),
            sender=str(message.get("sender") or "iMessage"),
            text=str(message.get("text") or ""),
            expense_date=str(message.get("date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")),
        )

    @traced("vqlake.expense_ingestor.parse_email_expense")
    def parse_email_expense(self, email_msg: Dict[str, Any]) -> ExpenseIngestResult:
        """Extracts and categorizes an expense from an Email dict."""
        return self._ingest_common(
            source="EMAIL",
            message_id=str(email_msg.get("message_id") or "EMAIL"),
            sender=str(email_msg.get("sender") or "Email"),
            subject=str(email_msg.get("subject") or ""),
            text=str(email_msg.get("body") or email_msg.get("text") or ""),
            expense_date=str(email_msg.get("date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")),
        )


@traced("vqlake.expense_ingestor.run_po_expense_tick")
def run_po_expense_tick(
    store: SSOTStore,
    *,
    imessages: Optional[Sequence[Dict[str, Any]]] = None,
    emails: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Bounded periodic tick handler wired into whatsapp_daemon.py."""
    ingestor = ExpenseIngestor(store=store)
    ingested_count = 0
    rejected_count = 0

    for msg in (imessages or []):
        res = ingestor.parse_imessage_expense(msg)
        if res.exit_code == 0:
            ingested_count += 1
        else:
            rejected_count += 1

    for em in (emails or []):
        res = ingestor.parse_email_expense(em)
        if res.exit_code == 0:
            ingested_count += 1
        else:
            rejected_count += 1

    return {
        "exit_code": 0,
        "ingested_expenses": ingested_count,
        "rejected_expenses": rejected_count,
    }
