from decimal import Decimal
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, field_validator, model_validator

class LedgerEntry(BaseModel):
    account_id: str = Field(..., min_length=1)
    entry_type: str = Field(..., pattern="^(DEBIT|CREDIT)$")
    amount_paisa: int = Field(..., gt=0)
    currency: str = Field(default="INR")

class TransactionPayload(BaseModel):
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
    event_id: str = Field(..., min_length=1)
    aggregate_type: str = Field(..., min_length=1)
    aggregate_id: str = Field(..., min_length=1)
    payload_json: str = Field(..., min_length=2)
    status: str = Field(default="PENDING", pattern="^(PENDING|PUBLISHED|DLQ)$")
    retry_count: int = Field(default=0, ge=0)
    error_message: Optional[str] = None

class ZohoInvoiceItem(BaseModel):
    item_id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    description: Optional[str] = None
    quantity: int = Field(..., gt=0)
    rate: Decimal = Field(..., gt=0)
    amount: Decimal = Field(..., gt=0)
    discount: Optional[Decimal] = Decimal("0.00")
    discount_amount: Optional[Decimal] = Decimal("0.00")

class ZohoInvoice(BaseModel):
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


class OrderLineItemRecord(BaseModel):
    name: str = Field(..., min_length=1)
    quantity: int = Field(..., gt=0)
    rate_paisa: int = Field(..., gt=0)
    amount_paisa: int = Field(..., gt=0)

    @field_validator("amount_paisa")
    @classmethod
    def validate_line_math(cls, v: int, info) -> int:
        data = info.data
        if "quantity" in data and "rate_paisa" in data:
            expected = data["quantity"] * data["rate_paisa"]
            if v != expected:
                raise ValueError(f"Line item math mismatch: {data['quantity']} * {data['rate_paisa']} != {v}")
        return v


class CustomerProfile(BaseModel):
    phone: str = Field(..., pattern=r"^[6-9]\d{9}$")
    customer_name: str = Field(..., min_length=1)
    aliases: List[str] = Field(default_factory=list)
    address: str = Field(..., min_length=1)
    pincode: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    email: Optional[str] = None
    preferred_carrier: str = Field(default="Trackon")
    preferred_bank: str = Field(default="PayZapp")
    payment_mode: str = Field(default="PREPAID", pattern="^(PREPAID|COD)$")
    order_count: int = Field(default=1, ge=1)
    last_order_id: Optional[str] = None


class WhatsAppOrderRecord(BaseModel):
    order_id: str = Field(..., min_length=1)
    sender: str = Field(default="Operator")
    timestamp_str: str = Field(default="")
    raw_text: str = Field(..., min_length=1)
    normalized_text: str = Field(..., min_length=1)
    customer_name: str = Field(..., min_length=1)
    phone: str = Field(..., pattern=r"^[6-9]\d{9}$")
    email: Optional[str] = None
    address: str = Field(..., min_length=1)
    pincode: Optional[str] = None
    goods_amount_paisa: int = Field(..., gt=0)
    courier_amount_paisa: int = Field(default=0, ge=0)
    discount_amount_paisa: int = Field(default=0, ge=0)
    total_amount_paisa: int = Field(..., gt=0)
    payment_mode: str = Field(..., pattern="^(PREPAID|COD)$")
    advance_amount_paisa: int = Field(default=0, ge=0)
    paid_amount_paisa: int = Field(default=0, ge=0)
    paid_to: Optional[str] = None
    courier_type: Optional[str] = None
    line_items: List[OrderLineItemRecord] = Field(default_factory=list)
    status: str = Field(default="INGESTED", pattern="^(INGESTED|POSTED_SLACK|HELD|INVOICE_BUILT|RECONCILED|FAILED)$")
    slack_ts: Optional[str] = None
    slack_channel: Optional[str] = None
    zoho_invoice_id: Optional[str] = None
    zoho_invoice_number: Optional[str] = None
    reconciliation_id: Optional[str] = None
    courier_partner: str = Field(default="UNKNOWN", pattern="^(UNKNOWN|DTDC|TRACKON)$")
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

    @field_validator("total_amount_paisa")
    @classmethod
    def validate_total_math(cls, v: int, info) -> int:
        data = info.data
        if "goods_amount_paisa" in data and "courier_amount_paisa" in data:
            discount = data.get("discount_amount_paisa", 0)
            expected = data["goods_amount_paisa"] + data["courier_amount_paisa"] - discount
            if v != expected:
                raise ValueError(f"Order total math mismatch: goods ({data['goods_amount_paisa']}) + courier ({data['courier_amount_paisa']}) - discount ({discount}) != {v}")
        return v



    @model_validator(mode="after")
    def validate_payment_bounds(self) -> "WhatsAppOrderRecord":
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
    transaction_id: str = Field(..., min_length=1)
    bank_account: str = Field(..., min_length=1)
    date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    amount_paisa: int = Field(..., gt=0)
    transaction_type: str = Field(default="CREDIT", pattern="^(CREDIT|DEBIT)$")
    reference_number: Optional[str] = None
    description: Optional[str] = None
    status: str = Field(default="UNMATCHED", pattern="^(UNMATCHED|MATCHED|RECONCILED)$")


class ReconciliationMatch(BaseModel):
    order_id: str = Field(..., min_length=1)
    transaction_id: str = Field(..., min_length=1)
    customer_name: str = Field(..., min_length=1)
    amount_paisa: int = Field(..., gt=0)
    bank_account: str = Field(..., min_length=1)
    match_type: str = Field(..., pattern="^(CONFIRMED_MATCH|AMBIGUOUS_MATCH|UNMATCHED_ORDER|UNMATCHED_TX)$")
    confidence_score: Any = Field(..., ge=0.0, le=1.0)
    notes: Optional[str] = None


class ReconciliationReport(BaseModel):
    total_orders_audited: int = Field(default=0, ge=0)
    confirmed_matches: List[ReconciliationMatch] = Field(default_factory=list)
    ambiguous_matches: List[ReconciliationMatch] = Field(default_factory=list)
    unmatched_orders: List[str] = Field(default_factory=list)
    unmatched_transactions: List[str] = Field(default_factory=list)
    total_reconciled_paisa: int = Field(default=0, ge=0)


class UPIPaymentSlip(BaseModel):
    upi_app: str = Field(default="Unknown")
    amount_paisa: int = Field(default=0, ge=0)
    utr: Optional[str] = None
    txn_id: Optional[str] = None
    target_upi_id: Optional[str] = None
    timestamp_str: Optional[str] = None
    raw_lines: List[str] = Field(default_factory=list)
    confidence: Any = Field(default=1.0, ge=0.0, le=1.0)


class CreditVerificationResult(BaseModel):
    credit_confirmed: bool = Field(default=False)
    matched_transaction_id: Optional[str] = None
    bank_account: Optional[str] = None
    credit_date: Optional[str] = None
    amount_paisa: int = Field(default=0, ge=0)
    rejection_reason: Optional[str] = None
    notes: str = Field(default="")


class ParcelDispatchPhoto(BaseModel):
    photo_sha256: str = Field(..., min_length=1)
    group_name: str = Field(default="VISHAL COURIER")
    capture_stage: str = Field(..., pattern="^(PRE_BOOKING_LABEL|POST_BOOKING_STICKER)$")
    customer_name: Optional[str] = None
    phone: Optional[str] = None
    pincode: Optional[str] = None
    courier_partner: Optional[str] = None
    awb_number: Optional[str] = None
    cod_amount_paisa: int = Field(default=0, ge=0)
    matched_order_id: Optional[str] = None
    paired_photo_sha256: Optional[str] = None
    raw_ocr_text: Optional[str] = None
    ingested_at: str = Field(...)


class CourierSheetEntry(BaseModel):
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

