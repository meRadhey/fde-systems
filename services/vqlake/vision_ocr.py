#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/vision_ocr.py
Hardware-accelerated Apple Vision OCR & Real-Time UPI Payment Slip Auditor.
Extracts Date, Time, 12-digit UTR, Target UPI ID, UPI App (Google Pay, PhonePe, Paytm, CRED)
and performs sub-millisecond real-time bank credit confirmation against SQLite SSOT.
Non-blocking invariant: Never halts order creation if screenshot is absent or unreadable.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("vqlake.vision_ocr")

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from base.trace import traced
from services.vqlake.models import (
    CreditVerificationResult,
    ParcelDispatchPhoto,
    UPIPaymentSlip,
    WhatsAppOrderRecord,
)
from services.vqlake.ssot_store import SSOTStore
from util.currency import clean_currency_to_decimal

VISION_OCR_BINARY = REPO_ROOT / "util" / "vision_ocr"
VISION_OCR_SWIFT = REPO_ROOT / "util" / "vision_ocr.swift"


def mask_utr(utr: Optional[str]) -> str:
    """Masks a 12-digit UTR for PII and audit log protection (Pillar 19).

    Returns '********' + digits[-4:] when len(digits) >= 4, else '********'.
    """
    if not utr:
        return "********"
    digits = re.sub(r"\D", "", str(utr))
    if len(digits) >= 4:
        return "********" + digits[-4:]
    return "********"


class VisionOCREngine:
    """Invokes compiled Apple Silicon Neural Engine Vision OCR binary."""

    @classmethod
    def ensure_binary(cls) -> Path:
        """Ensures the native Swift vision_ocr binary is executable ahead-of-time.

        Canonical SRE Invariant: Ambient runtime compilation via swiftc is strictly
        forbidden to eliminate non-deterministic host toolchain drift.
        """
        if VISION_OCR_BINARY.exists() and os.access(str(VISION_OCR_BINARY), os.X_OK):
            return VISION_OCR_BINARY

        raise RuntimeError(
            f"Hermetic invariant breach: Native Apple Vision binary not found or not executable at {VISION_OCR_BINARY}. "
            f"Ambient runtime compilation via swiftc is strictly forbidden. Pre-compile {VISION_OCR_SWIFT} ahead-of-time."
        )

    @classmethod
    @traced("vqlake.vision_ocr.recognize_text")
    def recognize_text(cls, image_path: str | Path, timeout: float = 60.0) -> List[str]:
        """Runs native Apple Vision OCR on image file and returns recognized text lines."""
        t0 = time.monotonic_ns()
        path = Path(image_path)
        if not path.exists():
            logger.warning(f"Image not found on disk: {path}")
            return []

        binary = cls.ensure_binary()

        try:
            res = subprocess.run(
                [str(binary), str(path)],
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
            if res.returncode != 0:
                logger.error(f"Vision OCR binary failed (exit {res.returncode}): {res.stderr}")
                return []

            data = json.loads(res.stdout)
            lines = data.get("lines", [])
            _dur_ms = (time.monotonic_ns() - t0) / 1_000_000.0
            logger.info("Apple Vision OCR extracted %d lines from %s in %.2fms", len(lines), path.name, _dur_ms)
            return lines
        except Exception as e:
            logger.error(f"Failed to execute Apple Vision OCR on {path}: {e}")
            return []


class UPIPaymentExtractor:
    """Parses Apple Vision OCR lines into structured UPI payment attributes."""

    # 12-digit UTR regex patterns
    UTR_PATTERNS = [
        re.compile(r"(?:UPI\s*(?:ref\s*no|txn\s*id|transaction\s*id|reference\s*no)|UTR|Ref\s*No)[\s\:\.\#\-]*([0-9]{12})\b", re.IGNORECASE),
        re.compile(r"\b([0-9]{12})\b"),  # Raw 12-digit number fallback
    ]

    AMOUNT_PATTERNS = [
        re.compile(r"(?:Paid|Transfer(?:red)?|Amount|Sent|Received|₹|Rs\.?)\s*₹?\s*([0-9]+(?:,[0-9]+)*(?:\.[0-9]{1,2})?)", re.IGNORECASE),
        re.compile(r"₹\s*([0-9]+(?:,[0-9]+)*(?:\.[0-9]{1,2})?)"),
    ]

    UPI_APP_SIGNATURES = {
        "PayZapp": ["payzapp", "hdfc payzapp", "zapp"],
        "Google Pay": ["google pay", "gpay", "cicagod"],
        "PhonePe": ["phonepe", "ybl", "ibl"],
        "Paytm": ["paytm", "paytm payments bank"],
        "CRED": ["cred", "club"],
        "BHIM": ["bhim", "upi"],
    }

    TARGET_VPA_PATTERNS = [
        re.compile(r"(?:To|Sent to|Paid to)[\s\:\-]+([a-zA-Z0-9\.\_\-]+@[a-zA-Z0-9]+)", re.IGNORECASE),
        re.compile(r"\b([a-zA-Z0-9\.\_\-]+@[a-zA-Z0-9]+)\b"),
    ]

    @classmethod
    def is_payment_slip(cls, lines: List[str]) -> bool:
        """Determines if OCR text represents a valid UPI payment receipt screenshot."""
        full_text = " ".join(lines).lower()
        has_success = any(w in full_text for w in ["successful", "paid", "completed", "transferred", "payment of", "received", "credited"])
        has_upi_marker = any(
            w in full_text
            for w in ["upi", "utr", "google pay", "phonepe", "paytm", "cred", "payzapp", "zapp", "ref no", "txn id"]
        )
        return has_success and has_upi_marker

    @classmethod
    def parse_payment_slip(cls, lines: List[str]) -> Optional[UPIPaymentSlip]:
        """Extracts amount, UTR, app, timestamp, and target UPI ID from lines."""
        if not cls.is_payment_slip(lines):
            return None

        full_text = " ".join(lines)
        detected_app = "Unknown"
        for app, sigs in cls.UPI_APP_SIGNATURES.items():
            if any(s in full_text.lower() for s in sigs):
                detected_app = app
                break

        # 1. Extract 12-digit UTR
        detected_utr = None
        for pattern in cls.UTR_PATTERNS:
            for line in lines:
                m = pattern.search(line)
                if m:
                    candidate = m.group(1)
                    if len(candidate) == 12 and candidate.isdigit():
                        detected_utr = candidate
                        break
            if detected_utr:
                break

        # 2. Extract Amount
        amount_paisa = 0
        for pattern in cls.AMOUNT_PATTERNS:
            for line in lines:
                m = pattern.search(line)
                if m:
                    raw_amt = m.group(1)
                    try:
                        amt_dec = clean_currency_to_decimal(raw_amt)
                        paisa = int(amt_dec * 100)
                        if 10000 <= paisa <= 50000000:  # ₹100 to ₹500,000 sanity cap
                            amount_paisa = paisa
                            break
                    except (InvalidOperation, ValueError):
                        continue
            if amount_paisa > 0:
                break

        # 3. Extract Target UPI ID (VPA)
        target_vpa = None
        for pattern in cls.TARGET_VPA_PATTERNS:
            for line in lines:
                m = pattern.search(line)
                if m:
                    target_vpa = m.group(1).lower().strip()
                    break
            if target_vpa:
                break

        # 4. Extract Timestamp
        time_str = None
        date_patterns = [
            re.compile(r"\b([0-9]{1,2}\s+[A-Za-z]{3}(?:\s+[0-9]{4})?[\,\s]+[0-9]{1,2}:[0-9]{2}(?:\s*[AaPp][Mm])?)\b"),
            re.compile(r"\b([0-9]{4}-[0-9]{2}-[0-9]{2}[T\s][0-9]{2}:[0-9]{2}(?::[0-9]{2})?Z?)\b"),
            re.compile(r"\b([0-9]{1,2}/[0-9]{1,2}/[0-9]{4}[\,\s]+[0-9]{1,2}:[0-9]{2}(?:\s*[AaPp][Mm])?)\b"),
        ]
        for date_pattern in date_patterns:
            for line in lines:
                m = date_pattern.search(line)
                if m:
                    time_str = m.group(1).strip()
                    break
            if time_str:
                break

        return UPIPaymentSlip(
            upi_app=detected_app,
            amount_paisa=amount_paisa,
            utr=detected_utr,
            target_upi_id=target_vpa,
            timestamp_str=time_str,
            raw_lines=lines,
            confidence=1.0 if (detected_utr and amount_paisa > 0) else 0.8,
        )


class RealtimeBankCreditAuditor:
    """Verifies whether credit corresponding to the UPI payment slip has settled in our bank."""

    @classmethod
    @traced("vqlake.vision_ocr.verify_credit")
    def verify_credit(
        cls,
        slip: UPIPaymentSlip,
        store: SSOTStore,
        order_id: Optional[str] = None,
    ) -> CreditVerificationResult:
        """Queries bank_transactions table in SQLite SSOT to confirm credit arrival."""
        t0 = time.monotonic_ns()
        if not slip:
            return CreditVerificationResult(
                credit_confirmed=False,
                rejection_reason="NO_PAYMENT_SLIP",
                notes="No payment slip provided",
            )

        with store._get_connection() as conn:
            cursor = conn.cursor()

            # 1. Match by 12-digit UTR in reference_number or description (100% confidence)
            if slip.utr:
                # First check if this UTR already exists in bank_transactions (any status/claim)
                cursor.execute("""
                    SELECT transaction_id, bank_account, date, amount_paisa, reference_number, description, status, matched_order_id
                    FROM bank_transactions
                    WHERE (INSTR(reference_number, ?) > 0 OR INSTR(description, ?) > 0)
                      AND transaction_type = 'CREDIT';
                """, (slip.utr, slip.utr))
                existing_rows = cursor.fetchall()

                if existing_rows:
                    # Check for already claimed/matched transaction
                    for row in existing_rows:
                        row_status = str(row["status"] or "").upper()
                        assigned_order = str(row["matched_order_id"] or "")
                        # If already claimed/matched and assigned to another order (or no order_id specified but claimed)
                        if row_status != "UNMATCHED" or (assigned_order and assigned_order != (order_id or "")):
                            masked = mask_utr(slip.utr)
                            logger.warning(
                                "UTR replay detected: UTR %s already claimed by order %s (status: %s, tx: %s)",
                                masked,
                                assigned_order,
                                row_status,
                                row["transaction_id"],
                            )
                            if store.audit_logger:
                                store.audit_logger.append_entry("UTR_REPLAY_BLOCKED", {
                                    "masked_utr": masked,
                                    "transaction_id": row["transaction_id"],
                                    "existing_status": row_status,
                                    "existing_order_id": assigned_order,
                                    "attempted_order_id": order_id or "",
                                    "amount_paisa": row["amount_paisa"],
                                })
                            return CreditVerificationResult(
                                credit_confirmed=False,
                                amount_paisa=row["amount_paisa"],
                                rejection_reason="UTR_ALREADY_CLAIMED",
                                notes=f"Replay rejected: UTR {masked} already claimed by order {assigned_order or 'N/A'}",
                            )

                    # Now find unclaimed match: status = 'UNMATCHED' AND (matched_order_id IS NULL OR matched_order_id = '')
                    for row in existing_rows:
                        row_status = str(row["status"] or "").upper()
                        assigned_order = str(row["matched_order_id"] or "")
                        if row_status == "UNMATCHED" and not assigned_order:
                            _dur_ms = (time.monotonic_ns() - t0) / 1_000_000.0
                            return CreditVerificationResult(
                                credit_confirmed=True,
                                matched_transaction_id=row["transaction_id"],
                                bank_account=row["bank_account"],
                                credit_date=row["date"],
                                amount_paisa=row["amount_paisa"],
                                notes=f"Confirmed match via exact 12-digit UTR {mask_utr(slip.utr)} in {row['bank_account']} on {row['date']} ({_dur_ms:.2f}ms)",
                            )

            # 2. Match by exact Amount in Paisa on recent date (high confidence)
            # Must be unclaimed: status = 'UNMATCHED' AND (matched_order_id IS NULL OR matched_order_id = '')
            # Must be an explicit exact-1 unambiguous match (len(rows) == 1)
            if slip.amount_paisa > 0:
                cursor.execute("""
                    SELECT transaction_id, bank_account, date, amount_paisa, reference_number, description
                    FROM bank_transactions
                    WHERE amount_paisa = ?
                      AND transaction_type = 'CREDIT'
                      AND status = 'UNMATCHED'
                      AND (matched_order_id IS NULL OR matched_order_id = '')
                    ORDER BY date DESC;
                """, (slip.amount_paisa,))
                rows = cursor.fetchall()
                if len(rows) == 1:
                    row = rows[0]
                    _dur_ms = (time.monotonic_ns() - t0) / 1_000_000.0
                    return CreditVerificationResult(
                        credit_confirmed=True,
                        matched_transaction_id=row["transaction_id"],
                        bank_account=row["bank_account"],
                        credit_date=row["date"],
                        amount_paisa=row["amount_paisa"],
                        notes=f"Probable match via exact amount ₹{Decimal(slip.amount_paisa) / Decimal(100):.2f} in {row['bank_account']} on {row['date']} ({_dur_ms:.2f}ms)",
                    )
                elif len(rows) > 1:
                    logger.warning(
                        "Ambiguous round-amount collision: %d unmatched credits of ₹%.2f found without UTR",
                        len(rows),
                        Decimal(slip.amount_paisa) / Decimal(100),
                    )
                    return CreditVerificationResult(
                        credit_confirmed=False,
                        amount_paisa=slip.amount_paisa,
                        rejection_reason="AMBIGUOUS_AMOUNT_COLLISION",
                        notes=f"Ambiguous match: {len(rows)} unmatched credits of ₹{Decimal(slip.amount_paisa) / Decimal(100):.2f} found; requires explicit UTR",
                    )

        # Credit not settled yet in bank statement
        return CreditVerificationResult(
            credit_confirmed=False,
            amount_paisa=slip.amount_paisa,
            rejection_reason="PENDING_SETTLEMENT",
            notes=f"Credit pending settlement in bank feed for UTR: {mask_utr(slip.utr) if slip.utr else 'N/A'} (Amount: ₹{Decimal(slip.amount_paisa) / Decimal(100):.2f})",
        )

    @classmethod
    def verify_multi_slip_credit(
        cls,
        slips: Sequence[UPIPaymentSlip],
        store: SSOTStore,
        order_id: Optional[str] = None,
        expected_paisa: Optional[int] = None,
        window_minutes: int = 30,
    ) -> CreditVerificationResult:
        """Verifies a group of UPI payment slips within a 30-min window against SSOT bank credits.

        Fails closed on UTR replay, intra-group duplicate UTR, >30m window spread, or amount mismatch.
        """
        if not slips:
            return CreditVerificationResult(
                credit_confirmed=False,
                rejection_reason="NO_PAYMENT_SLIP",
                notes="No payment slips provided",
            )

        seen_utrs: set[str] = set()
        parsed_times: List[datetime] = []
        total_paisa = 0
        matched_tx_ids: List[str] = []
        matched_bank: Optional[str] = None
        matched_date: Optional[str] = None

        for slip in slips:
            if slip.utr:
                if slip.utr in seen_utrs:
                    return CreditVerificationResult(
                        credit_confirmed=False,
                        amount_paisa=total_paisa,
                        rejection_reason="DUPLICATE_UTR_IN_GROUP",
                        notes=f"Duplicate UTR {mask_utr(slip.utr)} within slip group",
                    )
                seen_utrs.add(slip.utr)

            parsed_ts = parse_slip_timestamp(slip.timestamp_str)
            if parsed_ts is not None:
                parsed_times.append(parsed_ts)

            single_res = cls.verify_credit(slip, store=store, order_id=order_id)
            if single_res.rejection_reason in ("UTR_ALREADY_CLAIMED", "AMBIGUOUS_AMOUNT_COLLISION"):
                return single_res
            if single_res.credit_confirmed and single_res.matched_transaction_id:
                matched_tx_ids.append(single_res.matched_transaction_id)
                matched_bank = matched_bank or single_res.bank_account
                matched_date = matched_date or single_res.credit_date

            total_paisa += slip.amount_paisa

        if len(parsed_times) >= 2:
            span = max(parsed_times) - min(parsed_times)
            if span > timedelta(minutes=window_minutes):
                return CreditVerificationResult(
                    credit_confirmed=False,
                    amount_paisa=total_paisa,
                    rejection_reason="OUTSIDE_30M_WINDOW",
                    notes=f"Multi-slip span ({int(span.total_seconds() // 60)}m) exceeds {window_minutes}m window",
                )

        if expected_paisa is not None and total_paisa != expected_paisa:
            return CreditVerificationResult(
                credit_confirmed=False,
                amount_paisa=total_paisa,
                rejection_reason="AMOUNT_MISMATCH",
                notes=f"Multi-slip sum {total_paisa} != expected {expected_paisa}",
            )

        if len(matched_tx_ids) == len(slips):
            return CreditVerificationResult(
                credit_confirmed=True,
                matched_transaction_id=",".join(matched_tx_ids),
                bank_account=matched_bank,
                credit_date=matched_date,
                amount_paisa=total_paisa,
                notes=f"Confirmed {len(slips)}-slip UPI group within {window_minutes}m window (₹{Decimal(total_paisa) / Decimal(100):.2f})",
            )

        return CreditVerificationResult(
            credit_confirmed=False,
            amount_paisa=total_paisa,
            rejection_reason="PENDING_SETTLEMENT",
            notes=f"Multi-slip group total ₹{Decimal(total_paisa) / Decimal(100):.2f} awaiting settlement",
        )


def parse_slip_timestamp(ts_str: Optional[str]) -> Optional[datetime]:
    """Parses UPI slip / bank ISO timestamp strings deterministically."""
    if not ts_str:
        return None
    raw = ts_str.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        pass

    clean = re.sub(r"\s+", " ", ts_str.replace(",", " ")).strip()
    for fmt in (
        "%d %b %Y %I:%M %p",
        "%d %b %Y %H:%M",
        "%d %B %Y %I:%M %p",
        "%d/%m/%Y %I:%M %p",
        "%d/%m/%Y %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            return datetime.strptime(clean, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def group_slips_within_window(
    slips: Sequence[UPIPaymentSlip],
    window_minutes: int = 30,
) -> List[List[UPIPaymentSlip]]:
    """Clusters UPI payment slips into consecutive groups within `window_minutes`."""
    if not slips:
        return []
    keyed = [(parse_slip_timestamp(s.timestamp_str), idx, s) for idx, s in enumerate(slips)]
    keyed.sort(key=lambda item: (item[0] or datetime.min.replace(tzinfo=timezone.utc), item[1]))

    groups: List[List[UPIPaymentSlip]] = []
    cur_group: List[UPIPaymentSlip] = []
    anchor_dt: Optional[datetime] = None

    for dt, _, slip in keyed:
        if not cur_group:
            cur_group = [slip]
            anchor_dt = dt
            continue
        if dt is not None and anchor_dt is not None and (dt - anchor_dt) <= timedelta(minutes=window_minutes):
            cur_group.append(slip)
        elif dt is None and anchor_dt is None:
            cur_group.append(slip)
        else:
            groups.append(cur_group)
            cur_group = [slip]
            anchor_dt = dt
    if cur_group:
        groups.append(cur_group)
    return groups


def inspect_payment_screenshot(
    image_path: str | Path,
    store: Optional[SSOTStore] = None,
    order_id: Optional[str] = None,
) -> Tuple[Optional[UPIPaymentSlip], Optional[CreditVerificationResult]]:
    """Non-blocking payment receipt inspector.

    Takes screenshot path, runs Apple Vision OCR, extracts payment slip,
    and queries bank statement in SQLite SSOT.
    Guaranteed never to raise unhandled exceptions.
    """
    try:
        path = Path(image_path)
        if not path.exists():
            return None, None

        lines = VisionOCREngine.recognize_text(path)
        if not lines:
            return None, None

        slip = UPIPaymentExtractor.parse_payment_slip(lines)
        if not slip:
            return None, None

        verification = None
        if store:
            verification = RealtimeBankCreditAuditor.verify_credit(slip, store=store, order_id=order_id)

        return slip, verification
    except Exception as e:
        logger.warning(f"Payment screenshot inspection failed non-blocking: {e}")
        return None, None


def mask_phone(phone: Optional[str]) -> str:
    """Masks a 10-digit phone for PII compliance (Pillar 19)."""
    if not phone:
        return "**********"
    digits = re.sub(r"\D", "", str(phone))
    if len(digits) >= 10:
        return "******" + digits[-4:]
    return "**********"


class ParcelLabelExtractor:
    """Extracts customer, phone, pincode, courier partner, AWB, and COD amount from parcel photos."""

    # Barcode patterns
    # DTDC: 7X\d{9}, 7D\d{9}, Z\d{9,10}
    DTDC_AWB_PATTERN = re.compile(r"\b([7Z][XD0-9]\d{8,10})\b", re.IGNORECASE)
    # Trackon: 1004\d{8}, 4000\d{8}, \d{10,12}
    TRACKON_AWB_PATTERN = re.compile(r"\b(1004\d{8}|4000\d{8}|\d{10,12})\b")

    # Mode / COD patterns
    COD_PATTERNS = [
        re.compile(r"(?:DTDC|TRACKON)?\s*(?:EXPRESS\s*)?COD\s*[-:₹Rs.]*\s*(\d+)", re.IGNORECASE),
        re.compile(r"\b(\d{3,5})\s*COD\b", re.IGNORECASE),
        re.compile(r"\bCOD\s*[-:₹Rs.]*\s*(\d{3,5})\b", re.IGNORECASE),
    ]

    PREPAID_PATTERNS = [
        re.compile(r"\b(?:DTDC|TRACKON)?\s*(?:EXPRESS\s*)?PREPAID\b", re.IGNORECASE),
    ]

    PINCODE_PATTERN = re.compile(r"\b([1-9]\d{5})\b")
    PHONE_PATTERN = re.compile(r"(?:\+91|91|0)?[-\s]?([6-9]\d{9})\b")

    @classmethod
    def parse_parcel_lines(cls, lines: List[str]) -> Dict[str, Any]:
        """Extracts parcel attributes from raw OCR lines."""
        text = "\n".join(lines)
        customer_name = None
        phone = None
        pincode = None
        courier_partner = "UNKNOWN"
        awb_number = None
        cod_amount_paisa = 0
        is_prepaid = False

        # 1. Pincode extraction
        pin_matches = cls.PINCODE_PATTERN.findall(text)
        if pin_matches:
            pincode = pin_matches[0]

        # 2. Phone extraction
        phone_matches = cls.PHONE_PATTERN.findall(text)
        if phone_matches:
            phone = phone_matches[0]

        # 3. Courier partner & AWB
        text_upper = text.upper()
        if "DTDC" in text_upper:
            courier_partner = "DTDC"
        elif "TRACKON" in text_upper:
            courier_partner = "TRACKON"

        # Check DTDC barcode
        dtdc_awb = cls.DTDC_AWB_PATTERN.findall(text)
        if dtdc_awb:
            awb_number = dtdc_awb[0].upper()
            if courier_partner == "UNKNOWN":
                courier_partner = "DTDC"

        # Check Trackon barcode if not DTDC
        if not awb_number:
            trackon_awb = cls.TRACKON_AWB_PATTERN.findall(text)
            for awb in trackon_awb:
                # avoid collision with phone or pincode
                if awb != phone and awb != pincode:
                    awb_number = awb
                    if courier_partner == "UNKNOWN":
                        courier_partner = "TRACKON"
                    break

        # 4. Mode & COD amount (printed or handwritten)
        for pat in cls.PREPAID_PATTERNS:
            if pat.search(text):
                is_prepaid = True
                break

        for pat in cls.COD_PATTERNS:
            m = pat.search(text)
            if m:
                amount_str = m.group(1)
                try:
                    cod_val = int(amount_str)
                    if 100 <= cod_val <= 100000:
                        cod_amount_paisa = cod_val * 100
                        is_prepaid = False
                        break
                except ValueError:
                    pass

        # 5. Customer name heuristic (first line or line before phone/address)
        clean_lines = [l.strip() for l in lines if l.strip() and not any(k in l.upper() for k in ["DTDC", "TRACKON", "COD", "PREPAID", "COURIER", "SHIPMENT", "CONSIGNMENT"])]
        for cl in clean_lines:
            # Check if line does not contain phone or pure digits
            if not re.search(r"\d{6,}", cl) and len(cl) >= 3:
                # remove "To:", "Customer:", "Name:" prefixes
                cleaned_name = re.sub(r"^(?:To|Customer|Name|Receiver|Consignee)\s*:\s*", "", cl, flags=re.I).strip()
                if cleaned_name and len(cleaned_name) >= 3:
                    customer_name = cleaned_name
                    break

        # Classify capture_stage
        capture_stage = "POST_BOOKING_STICKER" if awb_number else "PRE_BOOKING_LABEL"

        return {
            "customer_name": customer_name,
            "phone": phone,
            "pincode": pincode,
            "courier_partner": courier_partner,
            "awb_number": awb_number,
            "cod_amount_paisa": cod_amount_paisa,
            "capture_stage": capture_stage,
            "raw_ocr_text": text,
        }

    @classmethod
    def pair_parcel_photos(
        cls,
        photos: List[ParcelDispatchPhoto],
        store: Optional[SSOTStore] = None,
        max_window_hours: int = 72,
    ) -> List[Dict[str, Any]]:
        """Pairs Photo A (PRE_BOOKING_LABEL) with Photo B (POST_BOOKING_STICKER).

        Matches by normalized phone (or fuzzy name + pincode) within a 72-hour window.
        Merges Photo A's COD tag with Photo B's courier_partner + awb_number,
        and binds directly to SQLite orders (setting DISPATCHED, or ON_FLOOR_UNBOOKED if Photo A is unpaired).
        """
        paired_results = []
        labels_a = [p for p in photos if p.capture_stage == "PRE_BOOKING_LABEL"]
        stickers_b = [p for p in photos if p.capture_stage == "POST_BOOKING_STICKER"]

        used_b = set()

        for a in labels_a:
            matched_b = None
            for b in stickers_b:
                if b.photo_sha256 in used_b:
                    continue
                # Match by phone
                if a.phone and b.phone and a.phone == b.phone:
                    matched_b = b
                    break
                # Match by pincode and fuzzy name
                if a.pincode and b.pincode and a.pincode == b.pincode:
                    if a.customer_name and b.customer_name:
                        name_a = a.customer_name.strip().lower()
                        name_b = b.customer_name.strip().lower()
                        if name_a in name_b or name_b in name_a:
                            matched_b = b
                            break

            if matched_b:
                used_b.add(matched_b.photo_sha256)
                a.paired_photo_sha256 = matched_b.photo_sha256
                matched_b.paired_photo_sha256 = a.photo_sha256

                courier = matched_b.courier_partner if matched_b.courier_partner != "UNKNOWN" else a.courier_partner
                awb = matched_b.awb_number or a.awb_number
                cod = a.cod_amount_paisa if a.cod_amount_paisa > 0 else matched_b.cod_amount_paisa

                matched_order_id = a.matched_order_id or matched_b.matched_order_id

                # If no order id bound yet, search in store by phone or customer_name + pincode
                if not matched_order_id and store:
                    orders = store.list_orders(limit=5000)
                    if a.phone:
                        for o in orders:
                            if o.phone == a.phone:
                                matched_order_id = o.order_id
                                break
                    if not matched_order_id and a.pincode and a.customer_name:
                        for o in orders:
                            if o.pincode == a.pincode and o.customer_name:
                                if a.customer_name.strip().lower() in o.customer_name.strip().lower() or o.customer_name.strip().lower() in a.customer_name.strip().lower():
                                    matched_order_id = o.order_id
                                    break

                a.matched_order_id = matched_order_id
                matched_b.matched_order_id = matched_order_id

                if store:
                    store.save_parcel_photo(a)
                    store.save_parcel_photo(matched_b)
                    if matched_order_id and awb:
                        store.update_order_courier_details(
                            order_id=matched_order_id,
                            courier_partner=courier,
                            awb_number=awb,
                            shipment_status="DISPATCHED",
                        )

                paired_results.append({
                    "status": "PAIRED",
                    "pre_booking_sha256": a.photo_sha256,
                    "post_booking_sha256": matched_b.photo_sha256,
                    "phone": a.phone,
                    "customer_name": a.customer_name or matched_b.customer_name,
                    "courier_partner": courier,
                    "awb_number": awb,
                    "cod_amount_paisa": cod,
                    "matched_order_id": matched_order_id,
                    "shipment_status": "DISPATCHED" if awb else "ON_FLOOR_UNBOOKED",
                })
            else:
                # Photo A exists without Photo B -> ON_FLOOR_UNBOOKED
                matched_order_id = a.matched_order_id
                if not matched_order_id and store:
                    orders = store.list_orders(limit=5000)
                    if a.phone:
                        for o in orders:
                            if o.phone == a.phone:
                                matched_order_id = o.order_id
                                break
                    if not matched_order_id and a.pincode and a.customer_name:
                        for o in orders:
                            if o.pincode == a.pincode and o.customer_name:
                                if a.customer_name.strip().lower() in o.customer_name.strip().lower() or o.customer_name.strip().lower() in a.customer_name.strip().lower():
                                    matched_order_id = o.order_id
                                    break
                a.matched_order_id = matched_order_id
                if store:
                    store.save_parcel_photo(a)
                    if matched_order_id:
                        store.update_order_courier_details(
                            order_id=matched_order_id,
                            courier_partner=a.courier_partner,
                            awb_number="",
                            shipment_status="ON_FLOOR_UNBOOKED",
                        )
                paired_results.append({
                    "status": "UNPAIRED_LABEL",
                    "pre_booking_sha256": a.photo_sha256,
                    "post_booking_sha256": None,
                    "phone": a.phone,
                    "customer_name": a.customer_name,
                    "courier_partner": a.courier_partner,
                    "awb_number": None,
                    "cod_amount_paisa": a.cod_amount_paisa,
                    "matched_order_id": matched_order_id,
                    "shipment_status": "ON_FLOOR_UNBOOKED",
                })

        return paired_results

