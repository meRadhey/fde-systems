import re
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def normalize_indian_phone(value: Any) -> str:
    """Normalizes Indian mobile numbers (+91/91/0 prefixes, spaces, hyphens) to 10 digits."""
    if not isinstance(value, str):
        raise ValueError("Phone must be a string")
    cleaned = re.sub(r"[\s\-()]+", "", value.strip())
    if cleaned.startswith("+91"):
        cleaned = cleaned[3:]
    elif len(cleaned) == 12 and cleaned.startswith("91"):
        cleaned = cleaned[2:]
    elif len(cleaned) == 11 and cleaned.startswith("0"):
        cleaned = cleaned[1:]
    if not re.fullmatch(r"[6-9]\d{9}", cleaned):
        raise ValueError(f"Invalid Indian mobile number: {value!r}")
    return cleaned


def _coerce_decimal_strict(value: Any) -> Decimal:
    """Explicit coercion boundary for monetary Decimal fields (rejects bool/invalid types)."""
    if isinstance(value, bool):
        raise ValueError("Boolean value is not valid for Decimal monetary field")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, str)) or type(value).__name__ == "float":
        try:
            return Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"Invalid Decimal value: {value!r}") from exc
    raise ValueError(f"Unsupported type for Decimal monetary field: {type(value).__name__}")


class LedgerEntry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    account_id: str = Field(..., min_length=1)
    entry_type: str = Field(..., pattern="^(DEBIT|CREDIT)$")
    amount_paisa: int = Field(..., gt=0)
    currency: str = Field(default="INR")


class TransactionPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    transaction_id: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    entries: List[LedgerEntry] = Field(..., min_length=2)

    @field_validator("entries")
    @classmethod
    def validate_double_entry(cls, v: List[LedgerEntry]) -> List[LedgerEntry]:
        total_debit = sum(e.amount_paisa for e in v if e.entry_type == "DEBIT")
        total_credit = sum(e.amount_paisa for e in v if e.entry_type == "CREDIT")
        if total_debit != total_credit:
            raise ValueError(f"Double-entry imbalance: total debits ({total_debit}) != total credits ({total_credit})")
        return v


class OutboxEvent(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    event_id: str = Field(..., min_length=1)
    aggregate_type: str = Field(..., min_length=1)
    aggregate_id: str = Field(..., min_length=1)
    payload_json: str = Field(..., min_length=2)
    status: str = Field(default="PENDING", pattern="^(PENDING|PUBLISHED|DLQ)$")
    retry_count: int = Field(default=0, ge=0)
    error_message: Optional[str] = None


class SyncOutboxRecord(BaseModel):
    """Three-way sync outbox state across SQLite SSOT -> Slack -> Zoho Books."""

    model_config = ConfigDict(strict=True, extra="forbid")

    outbox_id: str = Field(..., min_length=1)
    order_id: str = Field(..., min_length=1)
    target_system: str = Field(..., pattern="^(SQLITE|SLACK|ZOHO_BOOKS)$")
    payload_json: str = Field(..., min_length=2)
    status: str = Field(default="PENDING", pattern="^(PENDING|SYNCED|HELD|FAILED|DLQ)$")
    retry_count: int = Field(default=0, ge=0)
    error_message: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class ZohoInvoiceItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    item_id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    description: Optional[str] = None
    quantity: int = Field(..., gt=0)
    rate: Decimal = Field(..., ge=0)
    amount: Decimal = Field(..., ge=0)
    discount: Optional[Decimal] = Decimal("0.00")
    discount_amount: Optional[Decimal] = Decimal("0.00")

    @field_validator("rate", "amount", "discount", "discount_amount", mode="before")
    @classmethod
    def coerce_decimal_fields(cls, v: Any) -> Optional[Decimal]:
        if v is None:
            return None
        return _coerce_decimal_strict(v)


class ZohoInvoice(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    invoice_id: str = Field(..., min_length=1)
    invoice_number: str = Field(..., min_length=1)
    customer_name: str = Field(..., min_length=1)
    total: Decimal = Field(..., gt=0)
    balance: Decimal = Field(..., ge=0)
    status: str = Field(..., min_length=1)
    discount: Optional[Decimal] = Decimal("0.00")
    discount_type: Optional[str] = "entity_level"
    is_discount_before_tax: Optional[bool] = True
    line_items: List[ZohoInvoiceItem] = Field(..., min_length=1)

    @field_validator("total", "balance", "discount", mode="before")
    @classmethod
    def coerce_decimal_fields(cls, v: Any) -> Optional[Decimal]:
        if v is None:
            return None
        return _coerce_decimal_strict(v)


class OrderLineItemRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    name: str = Field(..., min_length=1)
    quantity: int = Field(..., gt=0)
    rate_paisa: int = Field(..., ge=0)
    amount_paisa: int = Field(..., ge=0)

    @model_validator(mode="after")
    def validate_line_math(self) -> "OrderLineItemRecord":
        expected = self.quantity * self.rate_paisa
        if self.amount_paisa != expected:
            raise ValueError(
                f"Line item math mismatch: {self.quantity} * {self.rate_paisa} != {self.amount_paisa}"
            )
        return self


class CustomerProfile(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    phone: str = Field(..., pattern=r"^[6-9]\d{9}$")

    @field_validator("phone", mode="before")
    @classmethod
    def _normalize_phone(cls, v: Any) -> str:
        return normalize_indian_phone(v)
    customer_name: str = Field(..., min_length=1)
    aliases: List[str] = Field(default_factory=list)
    address: str = Field(..., min_length=1)
    pincode: Optional[str] = None
    state: str = ""
    city: Optional[str] = None
    state: Optional[str] = None
    email: Optional[str] = None
    preferred_carrier: str = Field(default="Trackon")
    preferred_bank: str = Field(default="PayZapp")
    payment_mode: str = Field(default="PREPAID", pattern="^(PREPAID|COD)$")
    order_count: int = Field(default=1, ge=1)
    last_order_id: Optional[str] = None


class WhatsAppOrderRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    order_id: str = Field(..., min_length=1)
    sender: str = Field(default="Operator")
    timestamp_str: str = Field(default="")
    raw_text: str = Field(..., min_length=1)
    normalized_text: str = Field(..., min_length=1)
    customer_name: str = Field(..., min_length=1)
    phone: str = Field(..., pattern=r"^[6-9]\d{9}$")

    @field_validator("phone", mode="before")
    @classmethod
    def _normalize_phone(cls, v: Any) -> str:
        return normalize_indian_phone(v)
    email: Optional[str] = None
    address: str = Field(..., min_length=1)
    pincode: Optional[str] = None
    state: str = ""
    goods_amount_paisa: int = Field(..., ge=0)
    courier_amount_paisa: int = Field(default=0, ge=0)
    previous_pending_paisa: int = Field(default=0, ge=0)
    discount_amount_paisa: int = Field(default=0, ge=0)
    total_amount_paisa: int = Field(..., gt=0)
    payment_mode: str = Field(..., pattern="^(PREPAID|COD)$")
    advance_amount_paisa: int = Field(default=0, ge=0)
    paid_amount_paisa: int = Field(default=0, ge=0)
    received_amount_paisa: int = Field(default=0, ge=0)
    cod_amount_paisa: int = Field(default=0, ge=0)
    paid_to: Optional[str] = None
    courier_type: Optional[str] = None
    line_items: List[OrderLineItemRecord] = Field(default_factory=list)
    status: str = Field(default="INGESTED", pattern="^(INGESTED|POSTED_SLACK|HELD|INVOICE_BUILT|RECONCILED|FAILED)$")
    slack_ts: Optional[str] = None
    slack_channel: Optional[str] = None
    zoho_invoice_id: Optional[str] = None
    zoho_invoice_number: Optional[str] = None
    reconciliation_id: Optional[str] = None
    courier_partner: str = Field(
        default="UNKNOWN",
        pattern="^(UNKNOWN|DTDC|DTDC_AIR|TRACKON|PORTER|SHIPMOZO|DELHIVERY)$",
    )
    awb_number: Optional[str] = None
    shipment_status: str = Field(
        default="PENDING_DISPATCH",
        pattern="^(PENDING_DISPATCH|ON_FLOOR_UNBOOKED|DISPATCHED|DELIVERED|RTO|COD_LOST)$",
    )
    cod_remitted_paisa: int = Field(default=0, ge=0)
    cod_lost_paisa: int = Field(default=0, ge=0)
    cod_remittance_status: str = Field(
        default="NOT_APPLICABLE",
        pattern="^(NOT_APPLICABLE|PENDING|PARTIAL_REMITTED|REMITTED|RTO_RETURNED|LOST)$",
    )
    landmark: Optional[str] = None
    delivery_instructions: Optional[str] = None
    sync_outbox: str = Field(default="PENDING", pattern="^(PENDING|SYNCED|HELD|FAILED|DLQ)$")

    @model_validator(mode="after")
    def validate_total_math_and_payment_bounds(self) -> "WhatsAppOrderRecord":
        expected = (
            self.goods_amount_paisa
            + self.courier_amount_paisa
            + self.previous_pending_paisa
            - self.discount_amount_paisa
        )
        if self.total_amount_paisa != expected:
            raise ValueError(
                f"Order total math mismatch: goods ({self.goods_amount_paisa}) + "
                f"courier ({self.courier_amount_paisa}) + previous_pending ({self.previous_pending_paisa}) - "
                f"discount ({self.discount_amount_paisa}) != {self.total_amount_paisa}"
            )
        if not (0 <= self.advance_amount_paisa <= self.total_amount_paisa):
            raise ValueError(
                f"advance_amount_paisa ({self.advance_amount_paisa}) must be between 0 and total_amount_paisa ({self.total_amount_paisa})"
            )
        if not (0 <= self.paid_amount_paisa <= self.total_amount_paisa):
            raise ValueError(
                f"paid_amount_paisa ({self.paid_amount_paisa}) must be between 0 and total_amount_paisa ({self.total_amount_paisa})"
            )
        if self.payment_mode == "PREPAID" and self.advance_amount_paisa not in (0, self.total_amount_paisa):
            raise ValueError(
                f"PREPAID order advance_amount_paisa ({self.advance_amount_paisa}) must be 0 or total_amount_paisa ({self.total_amount_paisa})"
            )
        return self


class BankTransaction(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    transaction_id: str = Field(..., min_length=1)
    bank_account: str = Field(..., min_length=1)
    date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    amount_paisa: int = Field(..., gt=0)
    transaction_type: str = Field(default="CREDIT", pattern="^(CREDIT|DEBIT)$")
    reference_number: Optional[str] = None
    description: Optional[str] = None
    status: str = Field(default="UNMATCHED", pattern="^(UNMATCHED|MATCHED|RECONCILED)$")
    occurred_at: Optional[str] = None


class ReconciliationMatch(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    order_id: str = Field(..., min_length=1)
    transaction_id: str = Field(..., min_length=1)
    customer_name: str = Field(..., min_length=1)
    amount_paisa: int = Field(..., gt=0)
    bank_account: str = Field(..., min_length=1)
    match_type: str = Field(..., pattern="^(CONFIRMED_MATCH|AMBIGUOUS_MATCH|UNMATCHED_ORDER|UNMATCHED_TX)$")
    confidence_score: Any = Field(..., ge=0.0, le=1.0)
    notes: Optional[str] = None


class ReconciliationReport(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    total_orders_audited: int = Field(default=0, ge=0)
    confirmed_matches: List[ReconciliationMatch] = Field(default_factory=list)
    ambiguous_matches: List[ReconciliationMatch] = Field(default_factory=list)
    unmatched_orders: List[str] = Field(default_factory=list)
    unmatched_transactions: List[str] = Field(default_factory=list)
    total_reconciled_paisa: int = Field(default=0, ge=0)


class UPIPaymentSlip(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    upi_app: str = Field(default="Unknown")
    amount_paisa: int = Field(default=0, ge=0)
    utr: Optional[str] = None
    txn_id: Optional[str] = None
    target_upi_id: Optional[str] = None
    timestamp_str: Optional[str] = None
    raw_lines: List[str] = Field(default_factory=list)
    confidence: Any = Field(default=1.0, ge=0.0, le=1.0)


class CreditVerificationResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    credit_confirmed: bool = Field(default=False)
    matched_transaction_id: Optional[str] = None
    bank_account: Optional[str] = None
    credit_date: Optional[str] = None
    amount_paisa: int = Field(default=0, ge=0)
    rejection_reason: Optional[str] = None
    notes: str = Field(default="")


class ParcelDispatchPhoto(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    photo_sha256: str = Field(..., min_length=1)
    group_name: str = Field(default="VISHAL COURIER")
    capture_stage: str = Field(..., pattern="^(PRE_BOOKING_LABEL|POST_BOOKING_STICKER)$")
    customer_name: Optional[str] = None
    phone: Optional[str] = None
    pincode: Optional[str] = None
    state: str = ""
    courier_partner: Optional[str] = None
    awb_number: Optional[str] = None
    cod_amount_paisa: int = Field(default=0, ge=0)
    matched_order_id: Optional[str] = None
    paired_photo_sha256: Optional[str] = None
    raw_ocr_text: Optional[str] = None
    ingested_at: str = Field(...)


class CourierSheetEntry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    awb_number: str = Field(..., min_length=1)
    dispatch_date: Optional[str] = None
    courier_partner: Optional[str] = None
    customer_name: Optional[str] = None
    destination: Optional[str] = None
    cod_amount_paisa: int = Field(default=0, ge=0)
    delivery_status: str = Field(
        default="DISPATCHED",
        pattern="^(DISPATCHED|DELIVERED|RTO|LOST|REMITTED)$",
    )
    source_sha256: str = Field(..., min_length=1)
    matched_order_id: Optional[str] = None
    ingested_at: str = Field(...)
