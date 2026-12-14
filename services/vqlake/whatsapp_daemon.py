#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/whatsapp_daemon.py
Autonomous WhatsApp Web Ingestion Daemon for Normal Google Chrome.
Watches group 'Business talks only.' on Google Chrome (Zero-Virtual-DOM).
Extracts incoming customer orders and posts them to Slack #business-talks-only (C0AD21EQZQB)
for uninterrupted downstream Zoho Books invoice generation.
"""

from __future__ import annotations
from services.vqlake.zoho_invoice_auditor import ZohoInvoiceAuditor, DEFAULT_INVOICES_CACHE

import argparse
from decimal import Decimal
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
import urllib.error
import urllib.request
from base.trace import traced
from services.vqlake.circuit_breaker import slack_circuit_breaker, zoho_circuit_breaker, CircuitOpenError
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple
from pydantic import BaseModel, ConfigDict, Field


class CanonicalLineItem(BaseModel):
    """Strict Pydantic V2 line-item schema for canonicalized WhatsApp orders."""

    model_config = ConfigDict(extra="forbid")

    name: str
    quantity: int = Field(gt=0)
    unit_price: int = Field(ge=0)
    line_total: int = Field(ge=0)


class CanonicalOrder(BaseModel):
    """Strict Pydantic V2 ingress gate schema (extra='forbid') returning uniform JSON."""

    model_config = ConfigDict(extra="forbid")

    customer_name: str
    phone: str
    email: Optional[str] = None
    address: str
    pincode: Optional[str] = None
    items: List[CanonicalLineItem] = Field(default_factory=list)
    courier_charge: int = Field(default=0, ge=0)
    previous_pending: int = Field(default=0, ge=0)
    discount: int = Field(default=0, ge=0)
    advance_paid: int = Field(default=0, ge=0)
    balance_due: int = Field(default=0, ge=0)
    total_amount: int = Field(ge=0)
    payment_mode: str
    bank_account: str = "PayZapp"
    carrier: Optional[str] = None


def persist_canonical_order_to_ssot(
    order_id: str,
    raw_text: str,
    store: Optional[Any],
    normalized_text: Optional[str] = None,
    sender: str = "Operator",
    time_str: str = "",
) -> Tuple[Optional[WhatsAppOrderRecord], CanonicalOrder]:
    """Validates raw_text via CanonicalOrder (extra='forbid') and persists to SQLite SSOT."""
    canonical = WhatsAppNormalizer.canonicalize(raw_text, sender=sender, store=store)
    norm_txt = normalized_text if normalized_text is not None else WhatsAppNormalizer.normalize(raw_text, sender=sender, store=store)
    order_rec = WhatsAppNormalizer.to_order_record(
        order_id=order_id,
        raw_text=raw_text,
        normalized_text=norm_txt,
        sender=sender,
        time_str=time_str,
    )
    if store and order_rec:
        store.save_order(order_rec)
    return order_rec, canonical

logger = logging.getLogger("vqlake_whatsapp_daemon")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")



def mask_phone(phone: str) -> str:
    """Masks customer phone number for PII protection (Pillar 19).
    
    Returns '******' + last 4 digits if >= 4 digits exist, else '******'.
    """
    if not phone:
        return "******"
    digits = re.sub(r"\D", "", str(phone))
    if len(digits) >= 4:
        return "******" + digits[-4:]
    return "******"


def _redact_log_text(text: str) -> str:
    """Redacts customer phone numbers from freeform order text and prompts."""
    if not text:
        return ""
    # Redact line 3 of preformatted order if present
    lines = text.splitlines()
    if len(lines) >= 3 and lines[0].strip().lower() == "order":
        lines[2] = mask_phone(lines[2])
        text = "\n".join(lines)
    # Redact any 10-12 digit sequence
    return re.sub(r"(\b(?:\+?91)?[6-9]\d{9}\b)", lambda m: mask_phone(m.group(1)), text)

DEFAULT_GROUP_TITLE = "Business talks only."
DEFAULT_COURIER_GROUP_TITLE = "VISHAL COURIER"
DEFAULT_SLACK_CHANNEL = "C0AD21EQZQB"  # #business-talks-only
DEFAULT_STATE_FILE = Path.home() / ".vqlake" / "whatsapp_daemon_state.json"
APPLESCRIPT_FILE = Path(__file__).resolve().parent / "extract_whatsapp.applescript"
DEFAULT_MEDIA_DIR = Path.home() / ".vqlake" / "inbox" / "whatsapp_media"
DEFAULT_SHEETS_DIR = Path.home() / ".vqlake" / "inbox" / "courier_sheets"

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.vqlake.models import (
    CourierSheetEntry,
    CustomerProfile,
    OrderLineItemRecord,
    ParcelDispatchPhoto,
    WhatsAppOrderRecord,
)
from services.vqlake.pincode_resolver import PincodeResolver
from services.vqlake.sku_resolver import SKUResolver
from services.vqlake.ssot_store import SSOTStore
from services.vqlake.duckdb_reconciler import CourierSheetIngestor, DuckDBReconciler
from services.vqlake.vacuum_health_gate import evaluate_vacuum_health_gate
from services.vqlake.vision_ocr import (
    ParcelLabelExtractor,
    VisionOCREngine,
    inspect_payment_screenshot,
    mask_utr,
)
from services.vqlake.zoho_invoice_engine import (
    _build_live_zoho_creator,
    build_live_zoho_invoice_engine,
    load_zoho_runtime_config,
)


# =====================================================================
# 1. Deterministic Order Classification & Normalization
# =====================================================================

class WhatsAppNormalizer:
    """Deterministic extractor and normalizer for WhatsApp order text."""

    PHONE_RE = re.compile(r"\b([6-9]\d{9})\b")
    PINCODE_RE = re.compile(r"\b(\d{6})\b")
    EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
    EMOJI_LEAD_RE = re.compile(r"^[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F\s]+")
    GEO_WORDS = {
        "india", "delhi", "new delhi", "west bengal", "wb", "up", "uttar pradesh",
        "maharashtra", "kerala", "tamil nadu", "karnataka", "telangana",
        "andhra pradesh", "gujarat", "rajasthan", "punjab", "haryana",
        "mp", "madhya pradesh", "bihar", "odisha", "assam",
    }
    ORDER_KEYWORDS_RE = re.compile(
        r"\b(?:order|parcel|total|advance|cod|prepaid|zapp|payzapp|porter|trackon|dtdc|shipmozo|"
        r"troikka|mephro|goldbond|clenbuterol|testo|napro|termiva|termin|anavar|deca|sustanon|d-bol|"
        r"vanquiish|vanquish|pump|inject|complimentary|pending\s+old|"
        r"test\s*c\s*-\s*\d+|deca\s*-\s*\d+|"
        r"\d+\s*(?:pc|pcs|box|boxes|nos|tab|tabs|piece|pieces|x|\*))\b",
        re.IGNORECASE,
    )

    @staticmethod
    def _strip_emoji(text: str) -> str:
        return WhatsAppNormalizer.EMOJI_LEAD_RE.sub("", text or "").strip()

    @staticmethod
    def _normalize_courier_partner(text: str) -> Tuple[str, str]:
        """Normalizes courier text into (courier_partner_enum, display_courier_type)."""
        low = (text or "").lower()
        if re.search(r"\bdtdc\b.*\bair\b|\bdtdc_air\b", low):
            return ("DTDC_AIR", "DTDC By AIR")
        if re.search(r"\bdtdc\b", low):
            return ("DTDC", text.strip() or "DTDC")
        if re.search(r"\bporter\b", low):
            return ("PORTER", text.strip() or "Porter")
        if re.search(r"\bshipmozo\b", low):
            return ("SHIPMOZO", text.strip() or "ShipMozo")
        if re.search(r"\btrackon\b", low):
            return ("TRACKON", text.strip() or "Trackon")
        if re.search(r"\bdelhivery\b", low):
            return ("DELHIVERY", text.strip() or "Delhivery")
        return ("UNKNOWN", text.strip() or "Trackon")

    @classmethod
    def is_order(cls, text: str) -> bool:
        """Determines if the text contains a genuine order payload."""
        if not text or not text.strip():
            return False
        clean = text.replace("\xa0", " ").strip()

        # Bot confirmation messages and status broadcasts are dropped
        if clean.startswith("✅") or clean.startswith("🚨") or clean.startswith("⚠️") or clean.startswith("[CDP BOT"):
            return False

        has_phone = bool(cls.PHONE_RE.search(clean))
        has_keywords = bool(cls.ORDER_KEYWORDS_RE.search(clean))
        has_pincode = bool(cls.PINCODE_RE.search(clean))

        # Order must have a valid 10-digit Indian mobile and either product/order keywords or pincode
        if has_phone and (has_keywords or has_pincode):
            return True

        # Explicit 'order' trigger word at line start with any item/amount
        if clean.lower().startswith("order") and (has_phone or has_keywords):
            return True

        return False

    @classmethod
    def extract_phone(cls, text: str) -> Optional[str]:
        """Extracts 10-digit Indian phone number, handling spaces, prefixes, +91."""
        m = cls.PHONE_RE.search(text)
        if m:
            return m.group(1)
        m_spaced = re.search(
            r"(?:ph\.?|wp|mobile|mob|contact|cell)?\s*[:\-]?\s*(?:\+?91[\s\-]*)?([6-9]\d{4}[\s\-]*\d{5}|[6-9]\d{2}[\s\-]*\d{3}[\s\-]*\d{4})",
            text,
            re.I,
        )
        if m_spaced:
            digits = re.sub(r"\D", "", m_spaced.group(1))
            if len(digits) == 10 and digits[0] in "6789":
                return digits
        return None

    @classmethod
    def extract_customer_name(cls, text: str, sender: str = "") -> str:
        """Extracts candidate customer name from order header or sender."""
        clean = text.replace("\xa0", " ").strip()
        lines = [cls._strip_emoji(l.strip()) for l in clean.splitlines() if cls._strip_emoji(l.strip())]
        for l in lines[:4]:
            clean_l = re.sub(
                r"^(?:You\s*:\s*|Order\b\s*[:\-]*\s*|Name\s*[:\-]+\s*|#order\s*\/\s*|#order\s*)",
                "",
                l,
                flags=re.I,
            ).strip()
            if not clean_l:
                continue
            if re.match(r"^(?:phone|mobile|mob|wp|address|addr|add|pin|pincode|landmark|delivery|note)\s*[:\-]+", clean_l, re.I):
                continue
            email_m = cls.EMAIL_RE.search(clean_l)
            if email_m:
                clean_l = clean_l.replace(email_m.group(1), "").strip()
            phone_m = cls.PHONE_RE.search(clean_l)
            if phone_m:
                clean_l = clean_l[:phone_m.start()].strip()

            words = clean_l.split()
            valid_words = []
            for w in words:
                if any(c.isdigit() for c in w) or any(
                    kw in w.lower()
                    for kw in ["total", "cod", "advance", "prepaid", "zapp", "courier", "troikka", "mephro", "napro", "termiva", "deca", "termin"]
                ):
                    break
                valid_words.append(w)
            if valid_words:
                return " ".join(valid_words[:2]).strip(", :-")
        return sender or "Customer"

    @classmethod
    def format_clarification_prompt(cls, sender: str, candidate_name: str, missing_fields: List[str]) -> str:
        """Formats actionable clarification prompt for WhatsApp operator."""
        missing_str = "\n".join(f"• {m}" for m in missing_fields)
        return (
            f"⚠️ *Incomplete Order from {sender}*\n"
            f"Customer: *{candidate_name}*\n"
            f"Missing required fields:\n{missing_str}\n\n"
            f"Please reply with missing details in format:\n"
            f"Order\n"
            f"{candidate_name}\n"
            f"<10-digit Phone>\n"
            f"<Full Address with Pincode>\n"
            f"<Item> <Qty>pc x <Rate> = <Amount>\n"
            f"Total <Amount>\n"
            f"Paid to: PayZapp / HDFC OD"
        )

    @classmethod
    def enrich_and_normalize(
        cls,
        raw_text: str,
        sender: str = "",
        store: Optional[SSOTStore] = None,
    ) -> Tuple[str, Optional[CustomerProfile], List[str]]:
        """
        Deterministically normalizes and enriches order text for Slack #business-talks-only.
        Auto-fills repeat customer data (phone, address, pincode, carrier, bank) from SQLite SSOT in <0.1ms.
        Returns: (canonical_slack_text, matched_profile, missing_fields)
        """
        clean = raw_text.replace("\xa0", " ").strip()
        clean = re.sub(
            r"\b(?:YOUR\s+ORDER\s+IS\s+CONFIRMED|Your\s+order\s+is\s+confirmed)\b.*$",
            "",
            clean,
            flags=re.I,
        ).strip()

        # Step 1: Detect phone & candidate customer name
        extracted_phone = cls.extract_phone(clean)
        extracted_name = cls.extract_customer_name(clean, sender=sender)

        # Step 2: SSOT Profile lookup
        profile: Optional[CustomerProfile] = None
        if store:
            profile = store.get_customer_profile(phone=extracted_phone, name=extracted_name)

        # Canonical customer coordinates
        phone = extracted_phone or (profile.phone if profile else "")
        cust_name = (profile.customer_name if profile else extracted_name) or sender or "Customer"
        cust_name = re.sub(
            r"^(?:You\s*:\s*|Order\b\s*[:\-]*\s*|Name\s*[:\-]+\s*|#order\s*\/\s*|#order\s*)",
            "",
            cls._strip_emoji(cust_name),
            flags=re.I,
        ).strip()

        # Email
        email_m = cls.EMAIL_RE.search(clean)
        email = email_m.group(1) if email_m else (profile.email if profile else "")

        # Step 3: Extract Landmark, Delivery Instructions, and Labeled/Emoji lines first
        landmark_str = ""
        delivery_instr_str = ""
        labeled_addr_parts: List[str] = []
        labeled_pin = ""
        filtered_lines: List[str] = []

        for raw_l in clean.splitlines():
            stripped_l = raw_l.strip()
            if not stripped_l:
                continue
            no_emoji_l = cls._strip_emoji(stripped_l)
            is_house_emoji = raw_l.lstrip().startswith(("🏠", "📍"))
            is_pin_emoji = raw_l.lstrip().startswith("📮")

            lm_m = re.match(r"^landmark\s*[:\-]+\s*(.+)$", no_emoji_l, re.I)
            if lm_m:
                landmark_str = lm_m.group(1).strip()
                continue
            di_m = re.match(r"^(?:delivery\s*instructions?|instructions?|delivery\s*note)\s*[:\-]+\s*(.+)$", no_emoji_l, re.I)
            if di_m:
                delivery_instr_str = di_m.group(1).strip()
                continue
            addr_m = re.match(r"^(?:address|addr|add)\s*[:\-]+\s*(.+)$", no_emoji_l, re.I)
            if addr_m:
                labeled_addr_parts.append(addr_m.group(1).strip())
                continue
            if is_house_emoji and no_emoji_l:
                labeled_addr_parts.append(no_emoji_l)
                continue
            pin_m_lbl = re.match(r"^(?:pin\s*code|pincode|pin)\s*[:\-]+\s*(\d{6})$", no_emoji_l, re.I)
            if pin_m_lbl or (is_pin_emoji and cls.PINCODE_RE.fullmatch(no_emoji_l)):
                labeled_pin = pin_m_lbl.group(1) if pin_m_lbl else no_emoji_l
                continue
            filtered_lines.append(no_emoji_l)

        clean_for_split = "\n".join(filtered_lines)
        address_str = ", ".join(p for p in labeled_addr_parts if p).strip(", ")
        if labeled_pin and labeled_pin not in address_str:
            address_str = f"{address_str}, {labeled_pin}".strip(", ")

        items_payload = ""
        idx_phone = clean_for_split.find(extracted_phone) if extracted_phone else -1
        if idx_phone >= 0:
            header_part = clean_for_split[:idx_phone].strip()
            if email:
                header_part = header_part.replace(email, "").strip()
            header_part = re.sub(
                r"^(?:You\s*:\s*|Order\b\s*[:\-]*\s*|Name\s*[:\-]+\s*|#order\s*\/\s*|#order\s*)",
                "",
                header_part,
                flags=re.I,
            ).strip()
            words = header_part.split()
            if len(words) >= 2 and not cust_name:
                cust_name = f"{words[0]} {words[1]}"
                if not address_str:
                    address_str = " ".join(words[2:]).strip(", ")
            elif len(words) > 2 and not address_str:
                address_str = " ".join(words[2:]).strip(", ")

            after_phone = clean_for_split[idx_phone + len(extracted_phone):].strip()
            if email:
                after_phone = after_phone.replace(email, "").strip()
            after_phone = re.sub(r"^(?:pH\.no/WP|phone|mobile|mob|contact)\s*[:\-]?\s*", "", after_phone, flags=re.I).strip()

            # Check for item calculation pattern like "NAPROPHEN 6 x 350 = 2100" in after_phone
            calc_m = re.search(r"(\b\d+\s*(?:pc|pcs|box|boxes|nos|tab|tabs)?\s*[x\*]\s*\d+\s*=\s*\d+)", after_phone, re.I)
            if calc_m and not address_str:
                before_calc = after_phone[:calc_m.start()].rstrip()
                found_split = False
                if "\n" in before_calc:
                    nl_parts = [p.strip() for p in before_calc.splitlines() if p.strip()]
                    if len(nl_parts) >= 2:
                        address_str = ", ".join(nl_parts[:-1]).strip(", ")
                        after_phone = nl_parts[-1] + " " + after_phone[calc_m.start():].strip()
                        found_split = True

                if not found_split:
                    words = before_calc.split()
                    for n in (4, 3, 2, 1):
                        if len(words) >= n:
                            candidate = " ".join(words[-n:])
                            if (
                                not candidate.isdigit()
                                and not cls.PINCODE_RE.search(candidate)
                                and words[-n].lower() not in cls.GEO_WORDS
                                and SKUResolver.canonicalize(candidate)
                            ):
                                address_str = " ".join(words[:-n]).strip(", ")
                                after_phone = candidate + " " + after_phone[calc_m.start():].strip()
                                found_split = True
                                break

                if not found_split:
                    pincode_m = cls.PINCODE_RE.search(after_phone)
                    if pincode_m:
                        pin_end = pincode_m.end()
                        prod_split_m = cls.ORDER_KEYWORDS_RE.search(after_phone[pin_end:])
                        if prod_split_m:
                            cut_idx = pin_end + prod_split_m.start()
                            address_str = after_phone[:cut_idx].strip(", ")
                            after_phone = after_phone[cut_idx:].strip()
                        else:
                            address_str = after_phone[:pin_end].strip(", ")
                            after_phone = after_phone[pin_end:].strip()
            else:
                pincode_m = cls.PINCODE_RE.search(after_phone)
                if pincode_m and not address_str:
                    pin_end = pincode_m.end()
                    prod_split_m = cls.ORDER_KEYWORDS_RE.search(after_phone[pin_end:])
                    if prod_split_m:
                        cut_idx = pin_end + prod_split_m.start()
                        address_str = after_phone[:cut_idx].strip(", ")
                        after_phone = after_phone[cut_idx:].strip()
                    else:
                        address_str = after_phone[:pin_end].strip(", ")
                        after_phone = after_phone[pin_end:].strip()
                elif not address_str and "\n" in after_phone:
                    # Multi-line order without pincode: check if first line after phone is an address line
                    after_lines = [ln.strip() for ln in after_phone.splitlines() if ln.strip()]
                    if after_lines:
                        first_ln = after_lines[0]
                        is_item_or_meta = bool(
                            re.match(r"^(?:total|courier|shipping|paid\s*to|zapp|payzapp|hdfc|axis|cod|prepaid|porter|trackon|dtdc|shipmozo|delhivery)\b", first_ln, re.I)
                            or re.search(r"\b\d+\s*(?:pc|pcs|box|boxes|nos|tab|tabs)?\s*[x\*]\s*\d+\s*=\s*\d+", first_ln, re.I)
                            or re.match(r"^[A-Za-z][A-Za-z0-9\s]{1,30}\s*-\s*\d{2,6}$", first_ln)
                            or re.search(r"\b\d+\s*\+\s*\d+", first_ln)
                        )
                        if not is_item_or_meta and len(first_ln) >= 6:
                            address_str = first_ln.strip(", ")
                            after_phone = "\n".join(after_lines[1:])

            items_payload = after_phone
        else:
            name_idx = clean_for_split.lower().find(extracted_name.lower())
            if name_idx >= 0:
                items_payload = clean_for_split[name_idx + len(extracted_name):].strip()
            else:
                items_payload = clean_for_split

        # Repeat-customer address / pincode auto-enrichment from SQLite SSOT
        if profile:
            if (not address_str or len(address_str) < 10) and profile.address:
                address_str = profile.address
            if not PincodeResolver.extract_pincode(address_str) and profile.pincode:
                address_str = f"{address_str}, {profile.pincode}".strip(", ")
            elif not PincodeResolver.extract_pincode(address_str) and profile.address and PincodeResolver.extract_pincode(profile.address):
                if len(address_str) < 15:
                    address_str = profile.address

        # Step 4: Parse items, courier, total, payment
        items_payload = re.sub(r"\b(\d{1,2})\.(\d{3})\b", r"\1\2", items_payload)
        discount_m = re.search(r"After\s+discount\s+(\d+)", items_payload, re.I)
        cod_m = re.search(r"(\d+)\s*(?:CASH\s+ON\s+DELIVERY|COD\b)", items_payload, re.I)
        adv_m = re.search(r"(\d+)\s*advance\b", items_payload, re.I)
        split_bal_m = re.search(r"(\d+)\s*-\s*(\d+)\s*=\s*(\d+)", items_payload)
        bal_kw_m = re.search(r"(\d+)/?-?\s*BALANCE\b", items_payload, re.I)

        out_lines = ["Order", cust_name, phone]
        if email:
            out_lines.append(email)
        if address_str:
            out_lines.append(address_str)
        if landmark_str:
            out_lines.append(f"Landmark: {landmark_str}")
        if delivery_instr_str:
            out_lines.append(f"Delivery Instructions: {delivery_instr_str}")

        has_carrier = False
        has_bank = False
        has_total = False
        carrier_name = (profile.preferred_carrier if profile else "Trackon")
        bank_name = (profile.preferred_bank if profile else "PayZapp")

        # If complex COD structure
        if cod_m and adv_m and discount_m:
            final_amt = int(discount_m.group(1))
            cod_amt = int(cod_m.group(1))
            adv_amt = int(adv_m.group(1))
            item_raw = items_payload[:discount_m.start()].strip()
            item_m = re.search(r"([A-Za-z0-9\.\s]+?)\s*(\d+)\s*(?:PC|PCS|BOX|BOXES|NOS|TABS?)\b", item_raw, re.I)
            if item_m:
                prod_name = item_m.group(1).replace(".", "").strip()
                qty = int(item_m.group(2))
                rate = final_amt // qty if qty > 0 else final_amt
                out_lines.append(f"{prod_name} {qty}pc x {rate} = {final_amt}")
            else:
                out_lines.append(f"Goods {final_amt}")
            out_lines.append(f"Total {final_amt}")
            out_lines.append("COD")
            out_lines.append(f"{cod_amt} cash on delivery")
            out_lines.append(f"{adv_amt} advance received")
            out_lines.append(f"Paid to: {bank_name}")
            out_lines.append(f"{carrier_name} COD" if "COD" not in carrier_name else carrier_name)
            has_total = True
            has_bank = True
            has_carrier = True
        elif split_bal_m and bal_kw_m:
            gross_amt = int(split_bal_m.group(1))
            adv_amt = int(split_bal_m.group(2))
            bal_amt = int(split_bal_m.group(3))
            item_raw = items_payload[:split_bal_m.start()].strip()
            item_m = re.search(r"([A-Za-z0-9\.\s]+?)\s*(\d+)\s*(?:PC|PCS|BOX|BOXES|NOS|TABS?)\b", item_raw, re.I)
            if item_m:
                prod_name = item_m.group(1).replace(".", "").strip()
                qty = int(item_m.group(2))
                rate = gross_amt // qty if qty > 0 else gross_amt
                out_lines.append(f"{prod_name} {qty}pc x {rate} = {gross_amt}")
            else:
                out_lines.append(f"Goods {gross_amt}")
            out_lines.append(f"Total {gross_amt}")
            out_lines.append(f"{adv_amt} advance received")
            out_lines.append(f"{bal_amt} balance")
            if re.search(r"\bPrepaid\b", items_payload, re.I):
                out_lines.append("Prepaid")
            out_lines.append(f"Paid to: {bank_name}")
            carrier_m = re.search(r"\b(Trackon|DTDC|Porter|ShipMozo)\b", items_payload, re.I)
            out_lines.append(carrier_m.group(1).upper() if carrier_m else carrier_name)
            has_total = True
            has_bank = True
            has_carrier = True
        else:
            items_block = items_payload.replace("Paid to:", "PAID_TO_MARKER:")
            items_block = re.sub(
                r"\s+(Courier|Shipping|Total|COD|Prepaid|Porter|Trackon|DTDC|ShipMozo)\b",
                r"\n\1",
                items_block,
                flags=re.I,
            )
            items_block = items_block.replace("PAID_TO_MARKER:", "Paid to:")
            items_block = re.sub(
                r"(\b\d{2,5}\b)\s+(?!(?:pc|pcs|box|boxes|nos|tabs?|vials?|btls?|pending|old|previous|complimentary|free|advance|cash|cod|discount)\b)([A-Za-z])",
                r"\1\n\2",
                items_block,
                flags=re.I,
            )

            for l in items_block.splitlines():
                l_clean = cls._strip_emoji(l.strip())
                if not l_clean or l_clean.lower().startswith("order"):
                    continue

                m_paid = re.match(r"^paid\s*to\s*[:\-]+\s*(.+)$", l_clean, re.I)
                if m_paid:
                    raw_bank = m_paid.group(1).strip()
                    bank_name = "PayZapp" if raw_bank.lower() in ("zapp", "payzapp") else raw_bank
                    has_bank = True
                    out_lines.append(f"Paid to: {bank_name}")
                    continue

                if re.search(r"^\b(?:zapp|payzapp)\b$", l_clean, re.I):
                    bank_name = "PayZapp"
                    has_bank = True
                    continue
                elif re.search(r"^\bhdfc\b$", l_clean, re.I):
                    bank_name = "HDFC OD"
                    has_bank = True
                    continue
                elif re.search(r"^\baxis\b$", l_clean, re.I):
                    bank_name = "Axis Bank"
                    has_bank = True
                    continue

                m_carr = re.search(r"\b(trackon|shipmozo|dtdc|porter|delhivery)\b", l_clean, re.I)
                if m_carr:
                    carrier_name = l_clean
                    has_carrier = True
                    continue

                if re.match(r"^total\b", l_clean, re.I):
                    has_total = True
                    # Handle trailing Zapp/PayZapp on Total line (e.g. "Total 2300 Zapp")
                    if re.search(r"\b(?:zapp|payzapp)\b", l_clean, re.I):
                        bank_name = "PayZapp"
                        has_bank = True
                        l_clean = re.sub(r"\b(?:zapp|payzapp)\b", "", l_clean, flags=re.I).strip()
                    out_lines.append(l_clean)
                    continue

                if any(kw in l_clean.lower() for kw in ["courier", "shipping"]):
                    out_lines.append(l_clean)
                    continue

                out_lines.append(l_clean)

            if not any(l.lower().startswith("paid to:") for l in out_lines):
                out_lines.append(f"Paid to: {bank_name}")

            if carrier_name:
                out_lines.append(carrier_name)

        missing_fields = []
        if not phone or len(phone) != 10:
            missing_fields.append("10-digit Phone")
        resolved_pin = PincodeResolver.extract_pincode(address_str) or (profile.pincode if profile else None)
        if not address_str or len(address_str) < 10 or not resolved_pin:
            missing_fields.append("Shipping Address with Pincode")

        canonical_text = "\n".join(out_lines)
        return canonical_text, profile, missing_fields

    @classmethod
    def normalize(cls, raw_text: str, sender: str = "", store: Optional[SSOTStore] = None) -> str:
        """
        Normalizes raw order text into the canonical format for Slack #business-talks-only:
        Line 1: Order
        Line 2: Customer Name
        Line 3: 10-digit Phone
        Line 4: Email (optional)
        Line 5: Full Address with Pincode
        Line 6+: Line items (qty*rate or raw product syntax)
        Line N: Total / Payment Mode
        Line N+1: Courier designation (if present)
        """
        norm, _, _ = cls.enrich_and_normalize(raw_text, sender=sender, store=store)
        return norm

    @classmethod
    def canonicalize(
        cls,
        raw_text: str,
        sender: str = "Operator",
        store: Optional[Any] = None,
    ) -> CanonicalOrder:
        """Strict Pydantic V2 (extra='forbid') ingress gate returning uniform CanonicalOrder."""
        norm = cls.normalize(raw_text, sender=sender, store=store)
        lines = [cls._strip_emoji(l.strip()) for l in norm.splitlines() if cls._strip_emoji(l.strip())]
        start_idx = 1 if lines and lines[0].lower().startswith("order") else 0

        cust_name = lines[start_idx] if len(lines) > start_idx else "Unknown"
        phone = ""
        email: Optional[str] = None
        for ln in lines[start_idx:]:
            if not phone:
                pm = cls.PHONE_RE.search(ln)
                if pm:
                    phone = pm.group(1)
            if not email and "@" in ln:
                em = re.search(r"([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})", ln)
                if em:
                    email = em.group(1)

        pin_m = re.search(r"\b([1-9]\d{5})\b", norm)
        pincode = pin_m.group(1) if pin_m else None

        # Normalize raw_text copy for numeric extraction (dot-thousands + unicode multiply + commas)
        clean_raw = re.sub(r"\b(\d{1,2})\.(\d{3})\b", r"\1\2", raw_text)
        clean_raw = clean_raw.replace("×", "x").replace(",", "")

        items: List[CanonicalLineItem] = []
        # Pattern 1: Name qty [pc] x rate = total
        for m in re.finditer(
            r"([A-Za-z][A-Za-z0-9\s\.]{1,30}?)\s+(\d+)\s*(?:pc|pcs|box|boxes|nos|tabs?|bottles?)?\s*x\s*(\d+)\s*=\s*(\d+)",
            clean_raw,
            re.I,
        ):
            p_name = m.group(1).replace(".", "").strip()
            a, b, tot = int(m.group(2)), int(m.group(3)), int(m.group(4))
            # Handle rate x qty = total (e.g. Green 320x20=6400) vs qty x rate = total
            qty, rate = (b, a) if (a > 100 and b <= 100) else (a, b)
            items.append(CanonicalLineItem(name=p_name, quantity=qty, unit_price=rate, line_total=tot))

        # Pattern 2: Name qty pc gross_total (e.g. Napro 25 PC 5000 or Napro 25pc 6250)
        if not items:
            for m in re.finditer(
                r"([A-Za-z][A-Za-z0-9\s\.]{1,30}?)\s+(\d+)\s*(?:pc|pcs|box|boxes|nos|tabs?)\s+(\d{3,6})\b",
                clean_raw,
                re.I,
            ):
                p_name = m.group(1).replace(".", "").strip()
                qty = int(m.group(2))
                tot = int(m.group(3))
                rate = tot // qty if qty > 0 else tot
                items.append(CanonicalLineItem(name=p_name, quantity=qty, unit_price=rate, line_total=tot))

        items_sum = sum(it.line_total for it in items)

        # Previous pending
        prev_m = re.search(r"\+\s*(\d+)\s*\(\s*previous\s+pending\s*\)", clean_raw, re.I)
        previous_pending = int(prev_m.group(1)) if prev_m else 0

        # Courier charge
        courier_m = re.search(r"(?:courier(?:\s+charge)?|shipping)\s*[:\-]?\s*(\d+)", clean_raw, re.I)
        if not courier_m:
            # Inline +500=6900
            inline_c = re.search(r"=\s*\d+\s*\+\s*(\d+)\s*=\s*(\d+)", clean_raw)
            courier_charge = int(inline_c.group(1)) if inline_c else 0
        else:
            courier_charge = int(courier_m.group(1))

        # Discount
        disc_m = re.search(r"after\s+discount\s+(\d+)", clean_raw, re.I)
        if disc_m and items_sum > int(disc_m.group(1)):
            discount = items_sum - int(disc_m.group(1))
        else:
            discount = 0

        # Advance & Balance
        adv_m = re.search(r"(\d+)\s*advance(?:\s*\.\s*received|\s+received)?|advance\s+(\d+)", clean_raw, re.I)
        advance_paid = int(adv_m.group(1) or adv_m.group(2)) if adv_m else 0

        bal_m = re.search(r"(\d+)\s*(?:/-)?\s*balance|pending\s+(\d+)", clean_raw, re.I)
        if bal_m:
            balance_due = int(bal_m.group(1) or bal_m.group(2))
        elif re.search(r"\b(\d+)\s+cash\s+on\s+delivery\b", clean_raw, re.I):
            cod_m = re.search(r"\b(\d+)\s+cash\s+on\s+delivery\b", clean_raw, re.I)
            balance_due = int(cod_m.group(1)) if cod_m else 0
        else:
            balance_due = 0

        # Total amount
        tot_m = re.search(r"(?:^|\n)\s*total\s+(\d+)", clean_raw, re.I)
        if tot_m:
            total_amount = int(tot_m.group(1))
        elif disc_m:
            total_amount = int(disc_m.group(1)) + courier_charge
        elif balance_due > 0 and previous_pending > 0:
            total_amount = balance_due
        elif items_sum > 0:
            total_amount = items_sum + previous_pending + courier_charge - discount
        else:
            total_amount = balance_due

        # Payment mode
        if re.search(r"\b(?:cod|cash\s+on\s+delivery)\b", clean_raw, re.I):
            payment_mode = "COD"
        elif re.search(r"\bprepaid\b", clean_raw, re.I):
            payment_mode = "Prepaid"
        else:
            payment_mode = "Prepaid"

        # Carrier
        car_m = re.search(r"\b(Trackon|DTDC|Porter|ShipMozo|Delhivery|BlueDart)\b", clean_raw, re.I)
        carrier = car_m.group(1) if car_m else None

        # Address
        addr_lines = [
            ln for ln in lines[start_idx + 1 :]
            if ln != phone
            and (not email or email not in ln)
            and not re.match(r"^(?:Paid to:|COD$|Prepaid$|Trackon|DTDC|Porter|ShipMozo)", ln, re.I)
            and not re.search(r"(?:x\s*\d+\s*=|advance|balance|courier|total\s+\d+)", ln, re.I)
        ]
        address = ", ".join(addr_lines[:3]).strip() or "India"

        return CanonicalOrder(
            customer_name=cust_name,
            phone=phone,
            email=email,
            address=address,
            pincode=pincode,
            items=items,
            courier_charge=courier_charge,
            previous_pending=previous_pending,
            discount=discount,
            advance_paid=advance_paid,
            balance_due=balance_due,
            total_amount=total_amount,
            payment_mode=payment_mode,
            carrier=carrier,
        )

    @classmethod
    def to_order_record(
        cls,
        order_id: str,
        raw_text: str,
        normalized_text: str,
        sender: str = "Operator",
        time_str: str = "",
        allow_held: bool = False,
    ) -> Optional[WhatsAppOrderRecord]:
        """Parses normalized order text into a strict Pydantic V2 WhatsAppOrderRecord."""
        lines = [cls._strip_emoji(l.strip()) for l in normalized_text.splitlines() if cls._strip_emoji(l.strip())]
        if len(lines) < 3:
            return None
        start_idx = 1 if lines[0].lower().startswith("order") else 0
        if len(lines) - start_idx < 3:
            return None
        cust_name = re.sub(r"^(?:Name\s*[:\-]+\s*)", "", lines[start_idx], flags=re.I).strip()
        phone_m = cls.PHONE_RE.search(lines[start_idx + 1])
        phone = phone_m.group(1) if phone_m else ""
        if not phone:
            return None

        email = None
        addr_idx = start_idx + 2
        if addr_idx < len(lines) and "@" in lines[addr_idx]:
            email = lines[addr_idx]
            addr_idx += 1

        address = lines[addr_idx] if addr_idx < len(lines) else "India"
        address = re.sub(r"^(?:Address|Addr|Add)\s*[:\-]+\s*", "", address, flags=re.I).strip() or "India"
        pin_m = cls.PINCODE_RE.search(address)
        pincode = pin_m.group(1) if pin_m else None

        line_items: List[OrderLineItemRecord] = []
        courier_paisa = 0
        previous_pending_paisa = 0
        discount_paisa = 0
        total_paisa = 0
        advance_paisa = 0
        mode = "PREPAID"
        paid_to = None
        courier_type = "Trackon"
        courier_partner = "TRACKON"
        landmark: Optional[str] = None
        delivery_instructions: Optional[str] = None

        pending_product_name: Optional[str] = None
        for l in lines[addr_idx + 1:]:
            lm_m = re.match(r"^landmark\s*[:\-]+\s*(.+)$", l, re.I)
            if lm_m:
                landmark = lm_m.group(1).strip()
                continue
            di_m = re.match(r"^(?:delivery\s*instructions?|instructions?|delivery\s*note)\s*[:\-]+\s*(.+)$", l, re.I)
            if di_m:
                delivery_instructions = di_m.group(1).strip()
                continue

            # Expression: "2250 + 350 + 350 pending old = 2950"
            m_pending_expr = re.match(
                r"^(\d+)\s*\+\s*(\d+)\s*\+\s*(\d+)\s*(?:pending\s*old|old\s*pending|prev(?:ious)?\s*pending)\s*=\s*(\d+)$",
                l,
                re.I,
            )
            if m_pending_expr:
                courier_paisa = int(m_pending_expr.group(2)) * 100
                previous_pending_paisa = int(m_pending_expr.group(3)) * 100
                total_paisa = int(m_pending_expr.group(4)) * 100
                continue

            # Standalone pending old line: "pending old 350" or "350 pending old"
            m_prev_pending = re.match(
                r"^(?:(?:pending\s*old|old\s*pending|prev(?:ious)?\s*pending)\s*[:\-]?\s*(\d+)|(\d+)\s*(?:pending\s*old|old\s*pending|prev(?:ious)?\s*pending))$",
                l,
                re.I,
            )
            if m_prev_pending:
                amt_val = int(m_prev_pending.group(1) or m_prev_pending.group(2))
                previous_pending_paisa = amt_val * 100
                continue

            # Complimentary ₹0 line item: "1 pc Termin complimentary" or "Termin 1pc complimentary"
            m_comp = re.match(
                r"^(?:(\d+)\s*(?:pc|pcs|box|boxes|nos|tab|tabs|vial|vials|btl|btls)\s+([A-Za-z][A-Za-z0-9\s\-]*?)|([A-Za-z][A-Za-z0-9\s\-]*?)\s+(\d+)\s*(?:pc|pcs|box|boxes|nos|tab|tabs|vial|vials|btl|btls))\s*(?:complimentary|complementary|free)(?:\s*\(?0\)?)?$",
                l,
                re.I,
            )
            if m_comp:
                qty = int(m_comp.group(1) or m_comp.group(4))
                raw_name = (m_comp.group(2) or m_comp.group(3) or "").strip()
                canon_name = SKUResolver.canonicalize(raw_name) or raw_name or "Complimentary Item"
                line_items.append(OrderLineItemRecord(name=canon_name, quantity=qty, rate_paisa=0, amount_paisa=0))
                continue

            m_item = re.match(r"^(.*?)\s*(\d+)\s*(?:pc|pcs|box|boxes|nos|tab|tabs|vial|vials|btl|btls)?\s*[x\*]\s*(\d+)\s*=\s*(\d+)", l, re.I)
            if m_item:
                raw_name = m_item.group(1).strip() or pending_product_name or ""
                pending_product_name = None
                qty = int(m_item.group(2))
                rate = int(m_item.group(3))
                amt = int(m_item.group(4))

                if not raw_name:
                    # Check if address ends with a product token
                    addr_words = address.split()
                    for n in (4, 3, 2, 1):
                        if len(addr_words) >= n:
                            cand = " ".join(addr_words[-n:])
                            if not cand.isdigit() and SKUResolver.canonicalize(cand):
                                raw_name = cand
                                address = " ".join(addr_words[:-n]).strip(", ")
                                break

                canon_name = SKUResolver.canonicalize(raw_name) or raw_name or "Goods"
                if qty > 0:
                    if qty * rate == amt:
                        rate_p = rate * 100
                        amt_p = amt * 100
                    elif amt > 0 and amt % qty == 0:
                        rate_p = (amt // qty) * 100
                        amt_p = amt * 100
                    else:
                        rate_p = rate * 100
                        amt_p = qty * rate * 100
                    try:
                        line_items.append(OrderLineItemRecord(name=canon_name, quantity=qty, rate_paisa=rate_p, amount_paisa=amt_p))
                    except Exception:
                        pass
                continue

            m_simple = re.match(r"^(.*?)\s*(\d+)\s*(?:pc|pcs|box|boxes|nos|tab|tabs|vial|vials|btl|btls)\s*(?:@|x|\*|-)?\s*(?:rs\.?|inr|₹)?\s*(\d+)$", l, re.I)
            if m_simple:
                raw_name = m_simple.group(1).strip() or pending_product_name or ""
                pending_product_name = None
                qty = int(m_simple.group(2))
                amt = int(m_simple.group(3))
                rate = amt // qty if qty > 0 else amt

                if not raw_name:
                    addr_words = address.split()
                    for n in (4, 3, 2, 1):
                        if len(addr_words) >= n:
                            cand = " ".join(addr_words[-n:])
                            if not cand.isdigit() and SKUResolver.canonicalize(cand):
                                raw_name = cand
                                address = " ".join(addr_words[:-n]).strip(", ")
                                break

                canon_name = SKUResolver.canonicalize(raw_name) or raw_name or "Goods"
                line_items.append(OrderLineItemRecord(name=canon_name, quantity=qty, rate_paisa=rate * 100, amount_paisa=amt * 100))
                continue

            # Hyphen qty=1 item: "deca-2300", "test c-2000"
            m_hyphen = re.match(r"^([A-Za-z][A-Za-z0-9\s]{1,35}?)\s*-\s*(?:rs\.?|inr|₹)?\s*(\d{2,6})$", l, re.I)
            if m_hyphen and not re.match(r"^(?:pin|pincode|ph|phone|mob|mobile|sector|flat|plot|block|house)\b", m_hyphen.group(1).strip(), re.I):
                raw_name = m_hyphen.group(1).strip()
                amt = int(m_hyphen.group(2))
                canon_name = SKUResolver.canonicalize(raw_name) or raw_name
                line_items.append(OrderLineItemRecord(name=canon_name, quantity=1, rate_paisa=amt * 100, amount_paisa=amt * 100))
                continue

            m_cour = re.match(r"^(?:courier|shipping)(?:\s+charge)?\s*[:\-]?\s*(\d+)", l, re.I)
            if m_cour:
                courier_paisa = int(m_cour.group(1)) * 100
                continue

            m_disc = re.match(r"^(?:discount|less)\s*[:\-]?\s*(\d+)", l, re.I)
            if m_disc:
                discount_paisa = int(m_disc.group(1)) * 100
                continue

            m_tot = re.match(r"^total\s*[:\-]?\s*(?:rs\.?|inr|₹)?\s*(?:.*=\s*)?(\d+)", l, re.I)
            if m_tot:
                total_paisa = int(m_tot.group(1)) * 100
                if re.search(r"\b(?:zapp|payzapp)\b", l, re.I):
                    paid_to = "PayZapp"
                continue

            if re.search(r"\bCOD\b|cash on delivery", l, re.I):
                mode = "COD"
                continue
            if re.search(r"\bprepaid\b", l, re.I):
                mode = "PREPAID"
                continue
            if re.search(r"\badvance\b", l, re.I):
                m_adv = re.search(r"(\d+)\s*advance", l, re.I)
                if m_adv:
                    advance_paisa = int(m_adv.group(1)) * 100
                continue

            m_paid = re.search(r"paid\s*to\s*[:\-]+\s*([A-Za-z0-9_\s]+)", l, re.I)
            if m_paid:
                raw_paid = m_paid.group(1).strip()
                paid_to = "PayZapp" if raw_paid.lower() in ("zapp", "payzapp") else raw_paid
                continue
            elif "zapp" in l.lower() or "payzapp" in l.lower():
                paid_to = "PayZapp"
                continue
            elif "hdfc" in l.lower():
                paid_to = "HDFC OD"
                continue
            elif "axis" in l.lower():
                paid_to = "Axis Bank"
                continue

            m_carrier = re.search(r"\b(trackon|shipmozo|dtdc|porter|delhivery)\b", l, re.I)
            if m_carrier:
                courier_partner, courier_type = cls._normalize_courier_partner(l)
                continue

            if l.lower() in ("pending", "done", "ok", "confirmed", "order confirmed", "hold", "held"):
                continue

            if re.search(r"[A-Za-z]", l) and not l.isdigit():
                pending_product_name = l

        goods_paisa = sum(item.amount_paisa for item in line_items)
        if not line_items and total_paisa > 0:
            goods_paisa = max(total_paisa - courier_paisa - previous_pending_paisa + discount_paisa, 0)
            if goods_paisa > 0:
                line_items.append(OrderLineItemRecord(name="Goods", quantity=1, rate_paisa=goods_paisa, amount_paisa=goods_paisa))

        if total_paisa == 0:
            total_paisa = goods_paisa + courier_paisa + previous_pending_paisa - discount_paisa

        if total_paisa <= 0:
            return None

        order_status = "HELD" if (allow_held and (not pincode or address == "India")) else "INGESTED"
        sync_state = "HELD" if order_status == "HELD" else "PENDING"

        return WhatsAppOrderRecord(
            order_id=order_id,
            sender=sender,
            timestamp_str=time_str,
            raw_text=raw_text,
            normalized_text=normalized_text,
            customer_name=cust_name,
            phone=phone,
            email=email,
            address=address,
            pincode=pincode,
            goods_amount_paisa=goods_paisa,
            courier_amount_paisa=courier_paisa,
            previous_pending_paisa=previous_pending_paisa,
            discount_amount_paisa=discount_paisa,
            total_amount_paisa=total_paisa,
            payment_mode=mode,
            advance_amount_paisa=advance_paisa,
            paid_to=paid_to,
            courier_type=courier_type,
            courier_partner=courier_partner,
            landmark=landmark,
            delivery_instructions=delivery_instructions,
            status=order_status,
            sync_outbox=sync_state,
            line_items=line_items,
        )


# =====================================================================
# 2. Chrome WhatsApp Web Extractor (Zero-Virtual-DOM)
# =====================================================================

class ChromeWhatsAppExtractor:
    """
    Extracts live WhatsApp Web chat messages from Normal Google Chrome.
    Zero-Virtual-DOM: strictly reads innerText and attributes without clicking or typing.
    """

    @classmethod
    def extract_messages(cls, group_title: str = DEFAULT_GROUP_TITLE) -> List[Dict[str, Any]]:
        """Queries the WhatsApp Web tab in Google Chrome via AppleScript execution."""
        if not APPLESCRIPT_FILE.exists():
            logger.error(f"AppleScript file not found: {APPLESCRIPT_FILE}")
            return []

        try:
            proc = subprocess.run(
                ["osascript", str(APPLESCRIPT_FILE), group_title],
                capture_output=True,
                text=True,
                timeout=60.0,
            )
            stdout = proc.stdout.strip()
            if proc.returncode != 0:
                logger.warning(f"AppleScript error (code {proc.returncode}): {proc.stderr.strip()}")
                return []
            if stdout in ("NO_WA_TAB", "missing value", ""):
                logger.debug(f"WhatsApp Web tab status: {stdout}")
                return []

            data = json.loads(stdout)
            extracted = []

            # Process sidebar snippet (most recent message)
            sidebar_spans = data.get("inSidebar") or []
            if sidebar_spans:
                time_re = re.compile(r"^\d{1,2}:\d{2}\s*(?:am|pm)$", re.IGNORECASE)
                time_str = next((s for s in sidebar_spans if time_re.match(s)), "")

                # Detect sender: token right before ':'
                sender_str = "Operator"
                if ":" in sidebar_spans:
                    c_idx = sidebar_spans.index(":")
                    if c_idx > 0:
                        sender_str = sidebar_spans[c_idx - 1].strip()

                # Find genuine order message text:
                # 1) If ':' in spans, check spans after ':' first
                # 2) Fallback to any span matching is_order()
                msg_text = ""
                if ":" in sidebar_spans:
                    c_idx = sidebar_spans.index(":")
                    for s in sidebar_spans[c_idx + 1:]:
                        if WhatsAppNormalizer.is_order(s):
                            msg_text = s
                            break
                if not msg_text:
                    for s in reversed(sidebar_spans):
                        if WhatsAppNormalizer.is_order(s):
                            msg_text = s
                            break

                if msg_text:
                    extracted.append({
                        "source": "sidebar",
                        "group": group_title,
                        "time": time_str,
                        "sender": sender_str,
                        "text": msg_text,
                    })

            # Process main chat messages if active
            main_msgs = data.get("inMain") or []
            for m in main_msgs:
                extracted.append({
                    "source": "main",
                    "group": group_title,
                    "time": "",
                    "sender": "",
                    "text": m,
                })

            # Check media drops in inbox
            media_files = cls.sync_inbox_media()
            for mf in media_files:
                extracted.append({
                    "source": "media_drop",
                    "group": group_title,
                    "time": "",
                    "sender": "Operator",
                    "text": f"MEDIA_FILE:{mf}",
                    "media_path": str(mf),
                })

            return extracted
        except Exception as e:
            logger.debug(f"Chrome WhatsApp extraction notice: {e}")
            return []

    @classmethod
    def sync_inbox_media(cls, media_dir: Path = DEFAULT_MEDIA_DIR) -> List[Path]:
        """Scans local media drop folder and deduplicates files by sha256."""
        if not media_dir.exists():
            return []
        media_files = []
        for p in sorted(media_dir.glob("*")):
            if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                media_files.append(p)
        return media_files



# =====================================================================
# 3. Human-Attributed Slack Dispatcher
# =====================================================================

class SlackOrderDispatcher:
    """Dispatches validated order payloads to Slack #business-talks-only."""

    @classmethod
    def get_dispatch_token(cls, channel: str = DEFAULT_SLACK_CHANNEL) -> Tuple[str, str]:
        """
        Returns (token, token_type).
        Channel Invariant:
        - #business-talks-only (C0AD21EQZQB): ONLY VQ Orders WatchDog (SLACK_BOT_TOKEN / RANCHO_SLACK_BOT_TOKEN).
        - #meta-scuba-ui-watchdog (C0CBC1TMQM7): ONLY Meta Scuba WatchDog (META_SCUBA_SLACK_BOT_TOKEN).
        Cross-channel bot bleed is strictly blocked.
        """
        if channel == "C0CBC1TMQM7" or "meta-scuba" in channel.lower():
            bot_tok = os.environ.get("META_SCUBA_SLACK_BOT_TOKEN", "").strip()
            if bot_tok:
                return bot_tok, "BOT"
        else:
            # For C0AD21EQZQB (#business-talks-only) and all VQLake order channels:
            # MUST strictly use VQ Orders WatchDog tokens (B0ALLHTPW72)
            bot_tok = (
                os.environ.get("RANCHO_SLACK_BOT_TOKEN")
                or os.environ.get("SLACK_BOT_TOKEN")
                or os.environ.get("WHATSAPP_DAEMON_SLACK_BOT_TOKEN")
                or ""
            ).strip()
            if bot_tok:
                return bot_tok, "BOT"

        user_tok = os.environ.get("SLACK_USER_TOKEN", "").strip()
        if user_tok and user_tok.startswith("xoxp-"):
            return user_tok, "USER"

        return "", "NONE"

    @classmethod
    def build_order_blocks(
        cls,
        order: WhatsAppOrderRecord,
        channel: str = DEFAULT_SLACK_CHANNEL,
    ) -> List[Dict[str, Any]]:
        """Constructs an interactive Slack Block Kit payload with 1-Click action buttons."""
        prev_pending = getattr(order, "previous_pending_paisa", 0)
        expected_total = (
            order.goods_amount_paisa
            + order.courier_amount_paisa
            + prev_pending
            - order.discount_amount_paisa
        )
        if expected_total != order.total_amount_paisa:
            raise ValueError(
                f"Paisa math invariant violated: {order.goods_amount_paisa} + "
                f"{order.courier_amount_paisa} + {prev_pending} - {order.discount_amount_paisa} != {order.total_amount_paisa}"
            )

        total_inr = (Decimal(order.total_amount_paisa) / Decimal(100)).quantize(Decimal("0.01"))
        if order.payment_mode == "COD":
            adv_inr = (Decimal(order.advance_amount_paisa) / Decimal(100)).quantize(Decimal("0.01"))
            due_inr = (Decimal(order.total_amount_paisa - order.advance_amount_paisa) / Decimal(100)).quantize(Decimal("0.01"))
            payment_info = (
                f"COD (₹{adv_inr:,.2f} Adv, ₹{due_inr:,.2f} Due)"
                if order.advance_amount_paisa > 0
                else "COD (Full Collect)"
            )
        else:
            payment_info = f"PREPAID ({order.paid_to or 'Direct'})"

        items_summary = (
            "\n".join([
                (
                    f"• {item.name} ({item.quantity}x) = ₹0.00 (Complimentary)"
                    if item.amount_paisa == 0
                    else f"• {item.name} ({item.quantity}x) = ₹{(Decimal(item.amount_paisa) / Decimal(100)).quantize(Decimal('0.01')):,.2f}"
                )
                for item in order.line_items
            ])
            if order.line_items
            else "• Direct Order Entry"
        )
        extra_lines = []
        if order.courier_amount_paisa > 0:
            cour_inr = (Decimal(order.courier_amount_paisa) / Decimal(100)).quantize(Decimal("0.01"))
            extra_lines.append(f"• Courier Charge: ₹{cour_inr:,.2f}")
        if prev_pending > 0:
            pend_inr = (Decimal(prev_pending) / Decimal(100)).quantize(Decimal("0.01"))
            extra_lines.append(f"• Previous Pending Carry-Forward: ₹{pend_inr:,.2f}")
        if order.discount_amount_paisa > 0:
            disc_inr = (Decimal(order.discount_amount_paisa) / Decimal(100)).quantize(Decimal("0.01"))
            extra_lines.append(f"• Discount: -₹{disc_inr:,.2f}")
        if extra_lines:
            items_summary = f"{items_summary}\n" + "\n".join(extra_lines)

        addr_lines = [order.address]
        if getattr(order, "landmark", None):
            addr_lines.append(f"Landmark: {order.landmark}")
        if getattr(order, "delivery_instructions", None):
            addr_lines.append(f"Instructions: {order.delivery_instructions}")
        full_addr_text = "\n".join(addr_lines)
        carrier_display = order.courier_type or getattr(order, "courier_partner", "UNKNOWN")

        blocks: List[Dict[str, Any]] = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": f"📦 D2C Order: {order.customer_name[:100]}",
                    "emoji": True,
                },
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*👤 Customer:*\n{order.customer_name}"},
                    {"type": "mrkdwn", "text": f"*📞 Phone:*\n`{order.phone}`"},
                    {"type": "mrkdwn", "text": f"*💰 Total Amount:*\n*₹{total_inr:,.2f}*"},
                    {"type": "mrkdwn", "text": f"*💳 Payment:*\n{payment_info}"},
                    {"type": "mrkdwn", "text": f"*🚚 Carrier:*\n{carrier_display}"},
                    {"type": "mrkdwn", "text": f"*📮 Pincode:*\n`{order.pincode or 'N/A'}`"},
                ],
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*🏠 Delivery Address:*\n{full_addr_text}\n\n*📋 Line Items:*\n{items_summary}",
                },
            },
            {"type": "divider"},
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": "🧾 Generate Zoho Invoice",
                            "emoji": True,
                        },
                        "style": "primary",
                        "action_id": "order_generate_zoho",
                        "value": json.dumps({"order_id": order.order_id, "action": "create_invoice"}),
                    },
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": "💳 Reconcile Bank Txn",
                            "emoji": True,
                        },
                        "action_id": "order_reconcile_bank",
                        "value": json.dumps({"order_id": order.order_id, "action": "reconcile"}),
                    },
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": "⚠️ Flag HELD",
                            "emoji": True,
                        },
                        "style": "danger",
                        "action_id": "order_flag_held",
                        "value": json.dumps({"order_id": order.order_id, "action": "hold"}),
                    },
                ],
            },
            {
                "type": "context",
                "elements": [
                    {"type": "mrkdwn", "text": f"🆔 *Order ID:* `{order.order_id}`"},
                    {"type": "mrkdwn", "text": f"📍 *Channel:* `#{channel}`"},
                    {"type": "mrkdwn", "text": f"🕒 *Time:* `{order.timestamp_str or datetime.now().strftime('%I:%M %p')}`"},
                ],
            },
        ]
        return blocks

    @classmethod
    def post_order(
        cls,
        order_text: str,
        channel: str = DEFAULT_SLACK_CHANNEL,
        order_rec: Optional[WhatsAppOrderRecord] = None,
        blocks: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Sends canonical Order message to Slack with optional interactive Block Kit."""
        token, token_type = cls.get_dispatch_token(channel=channel)
        if not token:
            logger.error("No Slack token available for dispatch.")
            return False, None

        url = "https://slack.com/api/chat.postMessage"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        payload: Dict[str, Any] = {
            "channel": channel,
            "text": order_text,
        }
        computed_blocks = blocks or (cls.build_order_blocks(order_rec, channel=channel) if order_rec else None)
        if computed_blocks:
            payload["blocks"] = computed_blocks

        if token_type == "USER":
            payload["as_user"] = True

        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
        try:
            def _send() -> Tuple[bool, Optional[str]]:
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    res_data = json.loads(resp.read().decode("utf-8"))
                    if res_data.get("ok"):
                        ts = res_data.get("ts")
                        logger.info(f"Order posted to Slack {channel} as {token_type} (ts={ts})")
                        return True, ts
                    else:
                        logger.error(f"Slack API error: {res_data.get('error')}")
                        return False, None

            return slack_circuit_breaker.execute(_send)
        except Exception as e:
            logger.error(f"Failed to post to Slack: {e}")
            return False, None


# =====================================================================
# 4. State & Idempotency Store
# =====================================================================

class DaemonState:
    """Persists processed message hashes to prevent duplicate postings."""

    def __init__(self, state_file: Path = DEFAULT_STATE_FILE):
        self.state_file = state_file
        self.seen_hashes: set[str] = set()
        self.last_content_hash: Optional[str] = None
        self._load()

    def _load(self) -> None:
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
                self.seen_hashes = set(data.get("processed_hashes", []))
                self.last_content_hash = data.get("last_content_hash")
            except Exception as e:
                logger.warning(f"Failed to read state file: {e}")

    def save(self) -> None:
        tmp_path = None
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "updated_at": time.time(),
                "processed_hashes": sorted(list(self.seen_hashes))[-1000:],  # keep last 1000
                "last_content_hash": self.last_content_hash,
            }
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.state_file.parent,
                prefix="daemon_state_",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                json.dump(data, tmp, indent=2)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self.state_file)
        except Exception as e:
            logger.error(f"Failed to save state file: {e}")
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def compute_hash(self, text: str, time_str: str = "") -> str:
        norm = re.sub(r"\s+", " ", text).strip()
        h = hashlib.sha256(f"{time_str}_{norm}".encode("utf-8")).hexdigest()
        return h

    def compute_content_hash(self, text: str) -> str:
        norm = re.sub(r"\s+", " ", text).strip().lower()
        return hashlib.sha256(norm.encode("utf-8")).hexdigest()

    def is_consecutive_duplicate(self, text: str) -> bool:
        return self.last_content_hash is not None and self.compute_content_hash(text) == self.last_content_hash

    def record_last_content(self, text: str) -> None:
        self.last_content_hash = self.compute_content_hash(text)
        self.save()

    def is_seen(self, hash_val: str) -> bool:
        return hash_val in self.seen_hashes

    def mark_seen(self, hash_val: str) -> None:
        self.seen_hashes.add(hash_val)
        self.save()


# =====================================================================
# 5. Core Polling & Dispatch Loop
# =====================================================================

@traced("vqlake.whatsapp_daemon.poll_and_dispatch")
def poll_and_dispatch(
    state: DaemonState,
    store: Optional[SSOTStore] = None,
    group_title: str = DEFAULT_GROUP_TITLE,
    channel: str = DEFAULT_SLACK_CHANNEL,
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    """Polls normal Google Chrome for WhatsApp orders, writes to SQLite SSOT, and dispatches to Slack."""
    t0 = time.monotonic_ns()
    raw_msgs = ChromeWhatsAppExtractor.extract_messages(group_title=group_title)
    dispatched = []

    for item in raw_msgs:
        raw_text = item.get("text", "")
        time_str = item.get("time", "")
        sender_str = item.get("sender", "")

        if not WhatsAppNormalizer.is_order(raw_text):
            continue

        msg_hash = state.compute_hash(raw_text, time_str=time_str)
        if state.is_seen(msg_hash):
            continue
        if state.is_consecutive_duplicate(raw_text):
            logger.info("Duplicate consecutive WhatsApp message deduplicated.")
            state.mark_seen(msg_hash)
            dispatched.append({"status": "DUPLICATE_SKIPPED", "order_id": msg_hash[:16]})
            continue

        # Valid new order detected!
        formatted_order, profile, missing = WhatsAppNormalizer.enrich_and_normalize(
            raw_text, sender=sender_str, store=store
        )
        if missing:
            cand_name = profile.customer_name if profile else WhatsAppNormalizer.extract_customer_name(raw_text, sender=sender_str)
            clarification = WhatsAppNormalizer.format_clarification_prompt(sender_str, cand_name, missing)
            logger.warning(f"Incomplete order detected from {mask_phone(sender_str)}. Missing: {missing}.\n{_redact_log_text(clarification)}")
            dispatched.append({
                "status": "INCOMPLETE",
                "missing": missing,
                "clarification": clarification,
                "raw_text": raw_text,
            })
            state.mark_seen(msg_hash)
            continue

        if profile:
            logger.info(f"Order auto-enriched from SSOT profile: {profile.customer_name} ({mask_phone(profile.phone)})")
        else:
            logger.info(f"Incoming Order Detected from {mask_phone(sender_str)} ({time_str}):\n{_redact_log_text(formatted_order)}")

        # Non-blocking Apple Vision OCR check for UPI payment screenshot
        image_path = item.get("image_path")
        target_order_id = msg_hash[:16]
        if image_path:
            slip, credit_conf = inspect_payment_screenshot(image_path, store=store, order_id=target_order_id)
            if slip:
                masked_utr_val = mask_utr(slip.utr) if slip.utr else 'N/A'
                if credit_conf and credit_conf.credit_confirmed:
                    formatted_order += f"\nPayment Verified: UPI {slip.upi_app} (UTR: {masked_utr_val}) · Credited in {credit_conf.bank_account}"
                    if store and credit_conf.matched_transaction_id:
                        store.claim_bank_transaction(credit_conf.matched_transaction_id, target_order_id)
                else:
                    reason_suffix = f" ({credit_conf.rejection_reason})" if credit_conf and credit_conf.rejection_reason else ""
                    formatted_order += f"\nPayment Note: UPI {slip.upi_app} (UTR: {masked_utr_val}) · Settlement pending{reason_suffix}"

        # Persist to SQLite SSOT (status: INGESTED) via strict CanonicalOrder gate
        order_rec, _canonical_receipt = persist_canonical_order_to_ssot(
            order_id=msg_hash[:16],
            raw_text=raw_text,
            normalized_text=formatted_order,
            store=store,
            sender=sender_str,
            time_str=time_str,
        )

        if dry_run:
            logger.info("[DRY-RUN] Would post to Slack.")
            dispatched.append({"status": "DRY_RUN", "text": formatted_order})
            state.record_last_content(raw_text)
            state.mark_seen(msg_hash)
            continue

        success, slack_ts = SlackOrderDispatcher.post_order(
            formatted_order,
            channel=channel,
            order_rec=order_rec,
        )
        if success:
            state.record_last_content(raw_text)
            state.mark_seen(msg_hash)
            if store and order_rec:
                store.update_order_status(
                    order_rec.order_id,
                    status="POSTED_SLACK",
                    slack_ts=slack_ts,
                    slack_channel=channel,
                )
            dispatched.append({
                "status": "DISPATCHED",
                "slack_ts": slack_ts,
                "text": formatted_order,
                "order_id": order_rec.order_id if order_rec else msg_hash[:16],
            })
        else:
            logger.error("Failed to post order to Slack; will retry next poll.")

    return dispatched


class SlackThreadWatchdog:
    """Monitors Slack threads for Cloud Run 'Zoho HELD' alerts and auto-replies with verified SSOT data."""

    @classmethod
    def check_and_resolve_threads(
        cls,
        store: SSOTStore,
        channel: str = DEFAULT_SLACK_CHANNEL,
        slack_token: Optional[str] = None,
        zoho_engine: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """Scans POSTED_SLACK and HELD orders, checks thread replies, and resolves HELD orders automatically."""
        if channel == "C0CBC1TMQM7" or "meta-scuba" in channel.lower():
            token = slack_token or os.environ.get("META_SCUBA_SLACK_BOT_TOKEN", "")
        else:
            token = (
                slack_token
                or os.environ.get("RANCHO_SLACK_BOT_TOKEN")
                or os.environ.get("SLACK_BOT_TOKEN")
                or os.environ.get("WHATSAPP_DAEMON_SLACK_BOT_TOKEN", "")
            )
        if not token:
            return []

        posted_orders = store.list_orders(status="POSTED_SLACK")
        held_orders = store.list_orders(status="HELD")
        seen_order_ids: set[str] = set()
        candidate_orders: List[WhatsAppOrderRecord] = []
        for ord_rec in list(posted_orders) + list(held_orders):
            if ord_rec.order_id not in seen_order_ids:
                seen_order_ids.add(ord_rec.order_id)
                candidate_orders.append(ord_rec)
        resolved = []

        for order in candidate_orders:
            if not order.slack_ts:
                continue

            url = f"https://slack.com/api/conversations.replies?channel={channel}&ts={order.slack_ts}"
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
            try:
                def _fetch() -> Dict[str, Any]:
                    with urllib.request.urlopen(req, timeout=10.0) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                data = slack_circuit_breaker.execute(_fetch)
                messages = data.get("messages", [])
                replies_text = [m.get("text", "") for m in messages]

                # 1. Check if invoice was built
                inv_found = False
                for text in replies_text:
                    inv_m = re.search(r"Invoice\s+([A-Za-z0-9_\-\/]+)", text)
                    if inv_m:
                        inv_num = inv_m.group(1).strip()
                        store.update_order_status(
                            order.order_id,
                            status="INVOICE_BUILT",
                            zoho_invoice_number=inv_num,
                        )
                        logger.info(f"Watchdog: Order {order.order_id} -> Invoice {inv_num}")
                        resolved.append({"order_id": order.order_id, "status": "INVOICE_BUILT", "invoice": inv_num})
                        inv_found = True
                        break

                if inv_found:
                    continue

                # 1B. State-B Human Thread Reply Auto-Resolution (missing pincode / address)
                if not order.pincode or order.status == "HELD":
                    operator_pin: Optional[str] = None
                    operator_addr_line: Optional[str] = None
                    for t in replies_text[1:]:
                        t_clean = t.strip()
                        if not t_clean or t_clean.startswith((":warning:", ":white_check_mark:", "paid_to:", "phone:", "state:", "sku:")):
                            continue
                        pin_cand = PincodeResolver.extract_pincode(t_clean)
                        if pin_cand:
                            operator_pin = pin_cand
                            if len(t_clean) > 6 and not re.match(r"^(?:pin|pincode)\s*[:\-]?\s*\d{6}$", t_clean, re.I):
                                operator_addr_line = t_clean
                    if operator_pin:
                        updated_address = operator_addr_line or order.address
                        if operator_pin not in updated_address:
                            updated_address = f"{updated_address}, {operator_pin}".strip(", ")
                        pin_res = PincodeResolver.resolve(pincode=operator_pin, text=updated_address)
                        order.pincode = operator_pin
                        order.address = updated_address
                        order.status = "POSTED_SLACK"
                        order.sync_outbox = "PENDING"
                        store.save_order(order)
                        store.upsert_customer_profile(
                            CustomerProfile(
                                phone=order.phone,
                                customer_name=order.customer_name,
                                address=order.address,
                                pincode=operator_pin,
                                state=pin_res.get("state") if pin_res.get("state") != "Unknown" else None,
                                email=order.email,
                                preferred_carrier=order.courier_type or "Trackon",
                                preferred_bank=order.paid_to or "PayZapp",
                                payment_mode=order.payment_mode,
                                last_order_id=order.order_id,
                            )
                        )
                        blocks = SlackOrderDispatcher.build_order_blocks(order, channel=channel)
                        cls._post_thread_reply(
                            channel,
                            order.slack_ts,
                            f":white_check_mark: State-B Resolved: pincode `{operator_pin}` ({pin_res.get('state', 'India')})",
                            token,
                        )
                        from services.vqlake.zoho_invoice_engine import ZohoInvoiceEngine
                        engine = zoho_engine or ZohoInvoiceEngine(store=store)
                        zoho_res = engine.process_order(order)
                        zoho_payload = zoho_res.get("zoho_payload")
                        if zoho_payload is None:
                            zoho_payload, _ = ZohoInvoiceEngine.build_zoho_invoice_payload(
                                order,
                                catalog_path=getattr(engine, "catalog_path", None),
                            )
                        resolved.append({
                            "order_id": order.order_id,
                            "status": zoho_res.get("status", "POSTED_SLACK"),
                            "exit_code": zoho_res.get("exit_code", 0),
                            "pincode": operator_pin,
                            "slack_blocks": blocks,
                            "zoho_payload": zoho_payload,
                            "invoice_number": zoho_res.get("invoice_number"),
                        })
                        continue

                # 2. Check if order is HELD and needs autonomous resolution
                held_msg = next((t for t in reversed(replies_text) if ":warning: Zoho HELD" in t or "held" in t.lower() or "missing:" in t.lower() or "sawal:" in t.lower()), None)
                if held_msg:
                    already_replied = any(
                        any(k in t for k in ("paid_to:", "phone:", "state:", "pincode:", "sku:"))
                        for t in replies_text[1:]
                    )
                    if not already_replied:
                        prof = store.get_customer_profile(phone=order.phone, name=order.customer_name)
                        bank_to_reply = (prof.preferred_bank if prof else None) or order.paid_to or "PayZapp"

                        # A. Bank Resolution
                        if "bank kaun sa" in held_msg.lower() or "missing: paid_to" in held_msg.lower() or "paid_to" in held_msg.lower():
                            reply_text = f"paid_to: {bank_to_reply}"
                            if cls._post_thread_reply(channel, order.slack_ts, reply_text, token):
                                logger.info(f"Watchdog auto-resolved HELD bank for {order.order_id}: {reply_text}")
                                resolved.append({"order_id": order.order_id, "status": "RESOLVED_HELD_BANK", "reply": reply_text})

                        # B. Phone Resolution
                        elif "phone number do" in held_msg.lower() and prof and prof.phone:
                            reply_text = f"phone: {prof.phone}"
                            if cls._post_thread_reply(channel, order.slack_ts, reply_text, token):
                                logger.info(f"Watchdog auto-resolved HELD phone for {order.order_id}: {reply_text}")
                                resolved.append({"order_id": order.order_id, "status": "RESOLVED_HELD_PHONE", "reply": reply_text})

                        # C. Pincode & State Resolution
                        elif "pincode" in held_msg.lower() or "state" in held_msg.lower():
                            pin_res = PincodeResolver.resolve(
                                pincode=order.pincode,
                                city=order.address,
                                text=order.raw_text,
                            )
                            if pin_res.get("state") and pin_res["state"] != "Unknown":
                                reply_text = f"state: {pin_res['state']} (pincode: {pin_res.get('pincode', 'N/A')})"
                                if cls._post_thread_reply(channel, order.slack_ts, reply_text, token):
                                    logger.info(f"Watchdog auto-resolved HELD pincode/state for {order.order_id}: {reply_text}")
                                    resolved.append({"order_id": order.order_id, "status": "RESOLVED_HELD_PINCODE", "reply": reply_text})

                        # D. Item / SKU Mismatch Resolution
                        elif "item" in held_msg.lower() or "sku" in held_msg.lower() or "catalog" in held_msg.lower():
                            canonical_sku = None
                            for item in (order.line_items or []):
                                canonical_sku = SKUResolver.canonicalize(item.name)
                                if canonical_sku:
                                    break
                            if not canonical_sku:
                                canonical_sku = SKUResolver.canonicalize(order.raw_text)
                            if canonical_sku:
                                reply_text = f"sku: {canonical_sku}"
                                if cls._post_thread_reply(channel, order.slack_ts, reply_text, token):
                                    logger.info(f"Watchdog auto-resolved HELD SKU for {order.order_id}: {reply_text}")
                                    resolved.append({"order_id": order.order_id, "status": "RESOLVED_HELD_SKU", "reply": reply_text})
            except Exception as e:
                logger.warning(f"Watchdog error checking thread {order.slack_ts}: {e}")

        return resolved

    @classmethod
    def _post_thread_reply(cls, channel: str, thread_ts: str, text: str, token: str) -> bool:
        url = "https://slack.com/api/chat.postMessage"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        payload = {
            "channel": channel,
            "thread_ts": thread_ts,
            "text": text,
        }
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
        try:
            def _send() -> bool:
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    res_data = json.loads(resp.read().decode("utf-8"))
                    return bool(res_data.get("ok"))

            return slack_circuit_breaker.execute(_send)
        except Exception as e:
            logger.error(f"Failed to post thread reply: {e}")
            return False



def sync_invoices_from_slack(
    store: SSOTStore,
    channel: str = DEFAULT_SLACK_CHANNEL,
    slack_token: Optional[str] = None,
) -> int:
    t0 = time.monotonic_ns()
    """Checks Slack thread replies for POSTED_SLACK orders and updates SQLite when Zoho invoice is created."""
    if channel == "C0CBC1TMQM7" or "meta-scuba" in channel.lower():
        token = slack_token or os.environ.get("META_SCUBA_SLACK_BOT_TOKEN", "")
    else:
        token = (
            slack_token
            or os.environ.get("RANCHO_SLACK_BOT_TOKEN")
            or os.environ.get("SLACK_BOT_TOKEN")
            or os.environ.get("WHATSAPP_DAEMON_SLACK_BOT_TOKEN", "")
        )
    if not token:
        return 0

    posted_orders = store.list_orders(status="POSTED_SLACK")
    synced_count = 0

    for order in posted_orders:
        if not order.slack_ts:
            continue
        url = f"https://slack.com/api/conversations.replies?channel={channel}&ts={order.slack_ts}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            def _fetch_sync() -> Dict[str, Any]:
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            data = slack_circuit_breaker.execute(_fetch_sync)
            for m in data.get("messages", []):
                text = m.get("text", "")
                inv_m = re.search(r"Invoice\s+([A-Za-z0-9_\-\/]+)", text)
                if inv_m:
                    inv_num = inv_m.group(1).strip()
                    store.update_order_status(
                        order.order_id,
                        status="INVOICE_BUILT",
                        zoho_invoice_number=inv_num,
                    )
                    logger.info(f"Closed-loop sync: Order {order.order_id} -> Invoice {inv_num}")
                    synced_count += 1
                    break
        except Exception as e:
            logger.warning(f"Error checking replies for {order.slack_ts}: {e}")

    return synced_count


def run_reconciliation_cycle(
    store: SSOTStore,
    notify_slack: bool = True,
    channel: str = DEFAULT_SLACK_CHANNEL,
) -> Dict[str, Any]:
    """Runs DuckDB Two-Phase Bank Reconciliation and reports outcomes."""
    reconciler = DuckDBReconciler(store)
    report = reconciler.audit_reconciliation()
    logger.info(
        f"DuckDB Audit: {report.total_orders_audited} orders audited | "
        f"{len(report.confirmed_matches)} confirmed | "
        f"{len(report.ambiguous_matches)} ambiguous"
    )

    reconciled = reconciler.execute_reconciliation(report, notify_slack=notify_slack, channel=channel)
    return {
        "audited_orders": report.total_orders_audited,
        "confirmed_matches": len(report.confirmed_matches),
        "ambiguous_matches": len(report.ambiguous_matches),
        "unmatched_orders": len(report.unmatched_orders),
        "reconciled_records": reconciled,
    }


def run_periodic_maintenance_tick(
    store: SSOTStore,
    *,
    channel: str = DEFAULT_SLACK_CHANNEL,
    repo_root: Optional[Path] = None,
    secret_getter: Optional[Callable[[str], str]] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Runs periodic Slack thread resolution, live Zoho backlog invoicing, recon, and bounded audit."""
    try:
        resolved_threads = SlackThreadWatchdog.check_and_resolve_threads(store, channel=channel)
        engine = build_live_zoho_invoice_engine(
            store=store,
            repo_root=repo_root,
            secret_getter=secret_getter,
        )
        if engine.zoho_invoice_creator is None:
            raise RuntimeError("ZohoInvoiceEngine initialized without live zoho_invoice_creator")
        backlog_results = engine.process_backlog(limit=50)
        synced = sync_invoices_from_slack(store, channel=channel)
        recon = run_reconciliation_cycle(store, notify_slack=True, channel=channel)

        audit_report: Optional[Dict[str, Any]] = None
        try:
            if DEFAULT_INVOICES_CACHE.exists():
                def _run_audit() -> Dict[str, Any]:
                    cached_data = json.loads(DEFAULT_INVOICES_CACHE.read_text(encoding="utf-8"))
                    inv_list = cached_data.get("invoices", [])
                    return ZohoInvoiceAuditor(store=store).audit_invoices(inv_list[:50])
                audit_report = zoho_circuit_breaker.execute(_run_audit)
        except Exception as audit_err:
            logger.warning("Periodic Zoho invoice audit failed: %s", audit_err)
            evaluate_vacuum_health_gate(
                store=store,
                repo_root=repo_root,
                channel=channel,
                secret_getter=secret_getter,
                drift_reason=f"ZOHO_AUDIT_DRIFT: {type(audit_err).__name__}: {audit_err}",
                dry_run=dry_run,
            )

        return {
            "exit_code": 0,
            "resolved_threads": len(resolved_threads),
            "backlog_processed": len(backlog_results),
            "synced_invoices": synced,
            "reconciliation": recon,
            "audit_report": audit_report,
        }
    except Exception as exc:
        logger.error("Maintenance tick failed closed: %s", exc)
        gate_report = evaluate_vacuum_health_gate(
            store=store,
            repo_root=repo_root,
            channel=channel,
            secret_getter=secret_getter,
            drift_reason=f"MAINTENANCE_TICK_FAIL: {type(exc).__name__}: {exc}",
            dry_run=dry_run,
        )
        return {
            "exit_code": int(gate_report.exit_code),
            "status": gate_report.status,
            "error": str(exc),
        }


def run_daemon_loop(
    poll_interval: float = 3.0,
    group_title: str = DEFAULT_GROUP_TITLE,
    channel: str = DEFAULT_SLACK_CHANNEL,
    dry_run: bool = False,
) -> None:
    """Continuous background loop for launchd service with SQLite SSOT and DuckDB recon."""
    state = DaemonState()
    store = SSOTStore()
    logger.info(f"Starting VQLake WhatsApp Daemon monitoring '{group_title}' -> Slack #{channel} (interval={poll_interval}s)")

    running = True

    def _stop(signum: int, frame: Any) -> None:
        nonlocal running
        logger.info(f"Received signal {signum}. Shutting down cleanly.")
        running = False

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    tick_count = 0
    while running:
        try:
            poll_and_dispatch(state, store=store, group_title=group_title, channel=channel, dry_run=dry_run)

            # Periodic closed-loop thread poll, live Zoho backlog & bank recon every 10 ticks (~30s)
            tick_count += 1
            if tick_count % 10 == 0:
                run_periodic_maintenance_tick(
                    store=store,
                    channel=channel,
                    dry_run=dry_run,
                )
                try:
                    from services.vqlake.expense_ingestor import run_po_expense_tick

                    run_po_expense_tick(store=store)
                except Exception as po_exp_err:
                    logger.warning("Periodic PO/expense tick failed: %s", po_exp_err)
        except Exception as e:
            logger.error(f"Error in polling tick: {e}")
            evaluate_vacuum_health_gate(
                store=store,
                channel=channel,
                drift_reason=f"DAEMON_TICK_EXCEPTION: {type(e).__name__}: {e}",
                dry_run=dry_run,
            )
        time.sleep(poll_interval)

    logger.info("VQLake WhatsApp Daemon stopped.")



def install_launchd_service() -> bool:
    """Installs com.fde.vqlake.whatsapp_sync.plist into ~/Library/LaunchAgents/."""
    plist_path = Path.home() / "Library" / "LaunchAgents" / "com.fde.vqlake.whatsapp_sync.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)

    python_bin = sys.executable
    repo_root = Path(__file__).resolve().parent.parent.parent

    plist_content = f"""<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">
<plist version=\"1.0\">
<dict>
    <key>Label</key>
    <string>com.fde.vqlake.whatsapp_sync</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/zsh</string>
        <string>-lc</string>
        <string>export PATH=\"/opt/homebrew/bin:$PATH\"; python3 -m production.watchdog_probe &amp;&amp; {python_bin} -m services.vqlake.whatsapp_daemon --once</string>
    </array>
    <key>WorkingDirectory</key>
    <string>{repo_root}</string>
    <key>StartInterval</key>
    <integer>60</integer>
    <key>ThrottleInterval</key>
    <integer>30</integer>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>PYTHONPATH</key>
        <string>{repo_root}</string>
        <key>HOME</key>
        <string>{Path.home()}</string>
    </dict>
    <key>StandardOutPath</key>
    <string>{Path.home()}/Library/Logs/com.fde.vqlake.whatsapp_sync.log</string>
    <key>StandardErrorPath</key>
    <string>{Path.home()}/Library/Logs/com.fde.vqlake.whatsapp_sync_err.log</string>
</dict>
</plist>
"""
    plist_path.write_text(plist_content.strip() + "\n")
    logger.info(f"Installed launchd plist to {plist_path}")
    return True


def check_launchd_status() -> Dict[str, Any]:
    """Checks if com.fde.vqlake.whatsapp_sync is registered in launchctl."""
    plist_path = Path.home() / "Library" / "LaunchAgents" / "com.fde.vqlake.whatsapp_sync.plist"
    installed = plist_path.is_file()
    running = False
    try:
        import subprocess
        res = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=15)
        running = "com.fde.vqlake.whatsapp_sync" in res.stdout
    except Exception:
        pass
    return {
        "installed": installed,
        "running": running,
        "plist_path": str(plist_path),
        "interval_sec": 60,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="VQLake WhatsApp Order Ingestion Daemon")
    parser.add_argument("--watch", action="store_true", help="Run continuous background daemon")
    parser.add_argument("--once", action="store_true", help="Run single poll tick and exit")
    parser.add_argument("--interval", type=float, default=3.0, help="Polling interval in seconds (default 3.0)")
    parser.add_argument("--group", type=str, default=DEFAULT_GROUP_TITLE, help="WhatsApp group title")
    parser.add_argument("--channel", type=str, default=DEFAULT_SLACK_CHANNEL, help="Slack channel ID")
    parser.add_argument("--dry-run", action="store_true", help="Parse without posting to Slack")
    parser.add_argument("--audit", action="store_true", help="Run DuckDB Phase 1 reconciliation audit only")
    parser.add_argument("--reconcile", action="store_true", help="Run DuckDB Phase 1 audit + Phase 2 reconciliation")
    parser.add_argument("--sync-invoices", action="store_true", help="Sync invoice numbers from Slack into SQLite SSOT")
    parser.add_argument("--watchdog", action="store_true", help="Run Slack thread watchdog once to resolve HELD orders")
    parser.add_argument("--seed-profiles", action="store_true", help="Seed customer profiles from SSOT history")
    parser.add_argument("--ocr-image", type=str, help="Audit and OCR a local payment screenshot image file")
    parser.add_argument("--cod-truth-report", action="store_true", help="Generate 3-way COD leak and remittance truth report")
    parser.add_argument("--ingest-sheet", type=str, help="Ingest a courier dispatch/remittance sheet (CSV/TSV/Image)")
    parser.add_argument("--pair-parcels", action="store_true", help="Pair Photo A labels and Photo B stickers in media inbox")
    parser.add_argument("--install-launchd", action="store_true", help="Install com.fde.vqlake.whatsapp_sync launchd agent (60s)")
    parser.add_argument("--status", action="store_true", help="Check launchd sync service status")
    args = parser.parse_args()

    store = SSOTStore()

    if args.cod_truth_report:
        reconciler = DuckDBReconciler(store)
        report = reconciler.reconcile_cod_truth()
        print(json.dumps(report, indent=2))
        return 0
    elif args.ingest_sheet:
        entries = CourierSheetIngestor.ingest_file(args.ingest_sheet, store=store)
        print(json.dumps({"ingested_entries_count": len(entries), "entries": [e.model_dump() for e in entries]}, indent=2))
        return 0
    elif args.pair_parcels:
        # scan media dir, run OCR and pair
        photos = []
        if DEFAULT_MEDIA_DIR.exists():
            for p in DEFAULT_MEDIA_DIR.glob("*"):
                if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                    sha = hashlib.sha256(p.read_bytes()).hexdigest()
                    existing = store.get_parcel_photo(sha)
                    if existing:
                        photos.append(existing)
                    else:
                        lines = VisionOCREngine.recognize_text(p)
                        parsed = ParcelLabelExtractor.parse_parcel_lines(lines)
                        photo_obj = ParcelDispatchPhoto(
                            photo_sha256=sha,
                            group_name=DEFAULT_COURIER_GROUP_TITLE,
                            capture_stage=parsed["capture_stage"],
                            customer_name=parsed["customer_name"],
                            phone=parsed["phone"],
                            pincode=parsed["pincode"],
                            courier_partner=parsed["courier_partner"],
                            awb_number=parsed["awb_number"],
                            cod_amount_paisa=parsed["cod_amount_paisa"],
                            raw_ocr_text=parsed["raw_ocr_text"],
                            ingested_at=datetime.utcnow().isoformat(),
                        )
                        store.save_parcel_photo(photo_obj)
                        photos.append(photo_obj)
        paired = ParcelLabelExtractor.pair_parcel_photos(photos, store=store)
        print(json.dumps({"paired_parcels": paired}, indent=2))
        return 0
    elif args.ocr_image:
        slip, conf = inspect_payment_screenshot(args.ocr_image, store=store)
        print(json.dumps({
            "image": args.ocr_image,
            "slip": slip.model_dump() if slip else None,
            "bank_verification": conf.model_dump() if conf else None
        }, indent=2, default=str))
        return 0
    elif args.install_launchd:
        ok = install_launchd_service()
        status = check_launchd_status()
        print(json.dumps({"installed": ok, "status": status}, indent=2))
        return 0
    elif args.status:
        status = check_launchd_status()
        print(json.dumps(status, indent=2))
        return 0
    elif args.seed_profiles:
        count = store.seed_customer_profiles_from_history()
        print(json.dumps({"seeded_profiles_count": count}, indent=2))
        return 0
    elif args.watchdog:
        resolved = SlackThreadWatchdog.check_and_resolve_threads(store, channel=args.channel)
        print(json.dumps({"resolved_threads": resolved}, indent=2))
        return 0
    elif args.audit:
        reconciler = DuckDBReconciler(store)
        report = reconciler.audit_reconciliation()
        print(json.dumps(report.model_dump(), indent=2))
        return 0
    elif args.reconcile:
        res = run_reconciliation_cycle(store, notify_slack=True, channel=args.channel)
        print(json.dumps(res, indent=2))
        return 0
    elif args.sync_invoices:
        synced = sync_invoices_from_slack(store, channel=args.channel)
        print(json.dumps({"synced_invoices_count": synced}, indent=2))
        return 0
    elif args.watch:
        run_daemon_loop(
            poll_interval=args.interval,
            group_title=args.group,
            channel=args.channel,
            dry_run=args.dry_run,
        )
        return 0
    elif args.once:
        state = DaemonState()
        dispatched = poll_and_dispatch(
            state,
            store=store,
            group_title=args.group,
            channel=args.channel,
            dry_run=args.dry_run,
        )
        print(json.dumps(dispatched, indent=2))
        return 0
    else:
        # Default info output
        print("VQLake WhatsApp Web Daemon CLI")
        print("Usage:")
        print("  python3 services/vqlake/whatsapp_daemon.py --watch")
        print("  python3 services/vqlake/whatsapp_daemon.py --once [--dry-run]")
        print("  python3 services/vqlake/whatsapp_daemon.py --audit")
        print("  python3 services/vqlake/whatsapp_daemon.py --reconcile")
        print("  python3 services/vqlake/whatsapp_daemon.py --sync-invoices")
        print("  python3 services/vqlake/whatsapp_daemon.py --ocr-image <path>")
        print("  python3 services/vqlake/whatsapp_daemon.py --seed-profiles")
        print("  python3 services/vqlake/whatsapp_daemon.py --watchdog")
        return 0


if __name__ == "__main__":
    sys.exit(main())
