# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Canonical Pydantic V2 Schemas for LifeOps Subsystem (Archetype B: Signal/Pattern Engine)."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from enum import Enum
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, field_validator, model_validator


def _parse_exact_decimal(v: Any) -> Decimal:
    """Converts Decimal, int, or numeric str into finite 2-decimal place Decimal; rejects float/bool."""
    if type(v).__name__ == "float":
        raise TypeError(f"Float strictly banned. Use Decimal or string minor units; got {type(v).__name__}")
    if isinstance(v, bool) or not isinstance(v, (Decimal, int, str)):
        raise TypeError(f"Exact Decimal, int, or str required (got {type(v).__name__})")
    try:
        d = Decimal(str(v).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid Decimal value: {v!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Non-finite Decimal value forbidden: {v!r}")
    return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class LifeOpsCategory(str, Enum):
    """Canonical 8 LifeOps category classifications."""
    INSURANCE = "INSURANCE"
    TAX = "TAX"
    CREDIT_CARD = "CREDIT_CARD"
    EMI_RECURRING = "EMI_RECURRING"
    VEHICLE_COMPLIANCE = "VEHICLE_COMPLIANCE"
    GOV_ID_RENEWAL = "GOV_ID_RENEWAL"
    HOME_UTILITY = "HOME_UTILITY"
    SUBSCRIPTION_TRAP = "SUBSCRIPTION_TRAP"
    # Legacy backward-compatibility aliases
    CAR_INSURANCE = "INSURANCE"
    MEDICAL_INSURANCE = "INSURANCE"
    UTILITY_BILL = "HOME_UTILITY"
    CREDIT_CARD_BILL = "CREDIT_CARD"
    TAX_FILING = "TAX"
    IMPORTANT_EMAIL = "HOME_UTILITY"


class EscalationStatus(str, Enum):
    """Lifecycle escalation states for policies and bills."""
    PENDING = "PENDING"
    STATEMENT_PENDING = "STATEMENT_PENDING"
    STATEMENT_GENERATED = "STATEMENT_GENERATED"
    NOTIFIED = "NOTIFIED"
    ESCALATED = "ESCALATED"
    SETTLED = "SETTLED"
    EXPIRED = "EXPIRED"


class VerificationSource(str, Enum):
    """Verification provenance for settled payments."""
    IMESSAGE_ONLY = "IMESSAGE_ONLY"
    EMAIL_ONLY = "EMAIL_ONLY"
    DUAL_VERIFIED = "DUAL_VERIFIED"
    MANUAL_CONFIRMED = "MANUAL_CONFIRMED"


class LifeOpsItem(BaseModel):
    """Canonical model for life operations policies, bills, and communications."""
    item_id: str = Field(..., min_length=1, description="Deterministic unique identifier")
    title: str = Field(..., min_length=1, description="Title of the policy, bill, or subscription")
    category: LifeOpsCategory = Field(..., description="Canonical life operations category")
    amount: Decimal = Field(..., description="Base payable amount in INR Decimal")
    late_fee: Decimal = Field(default=Decimal("0.00"), description="Late fee or penalty in INR Decimal")
    total_payable: Decimal = Field(..., description="Total payable amount in INR Decimal")
    due_date: datetime = Field(..., description="RFC3339 due date and time")
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="Creation timestamp",
    )
    status: EscalationStatus = Field(
        default=EscalationStatus.PENDING,
        description="Current escalation status",
    )
    recurrence_days: Optional[int] = Field(
        default=None,
        description="Recurrence cycle in days for roll-forward upon settlement (e.g. 30, 365, 180)",
    )
    last_settled_at: Optional[datetime] = Field(default=None, description="Timestamp of last settlement")
    verification_source: Optional[VerificationSource] = Field(default=None, description="Provenance badge")
    proof_snippet: Optional[str] = Field(default=None, description="Redacted proof text snippet")
    metadata: Dict[str, Any] = Field(default_factory=dict, description="Metadata dictionary")

    @field_validator("amount", "late_fee", "total_payable", mode="before")
    @classmethod
    def validate_decimal_fields(cls, v: Any) -> Decimal:
        return _parse_exact_decimal(v)

    @field_validator("category", mode="before")
    @classmethod
    def normalize_category(cls, v: Any) -> LifeOpsCategory:
        if isinstance(v, LifeOpsCategory):
            return v
        s = str(v).strip().upper()
        # Direct lookup or map legacy aliases
        legacy_map = {
            "CAR_INSURANCE": LifeOpsCategory.INSURANCE,
            "MEDICAL_INSURANCE": LifeOpsCategory.INSURANCE,
            "UTILITY_BILL": LifeOpsCategory.HOME_UTILITY,
            "CREDIT_CARD_BILL": LifeOpsCategory.CREDIT_CARD,
            "TAX_FILING": LifeOpsCategory.TAX,
            "IMPORTANT_EMAIL": LifeOpsCategory.HOME_UTILITY,
        }
        if s in legacy_map:
            return legacy_map[s]
        try:
            return LifeOpsCategory(s)
        except ValueError:
            raise ValueError(f"Unknown LifeOpsCategory: {v!r}")

    @model_validator(mode="after")
    def validate_math_invariants(self) -> "LifeOpsItem":
        if self.amount < Decimal("0.00"):
            raise ValueError(f"Amount cannot be negative: {self.amount}")
        if self.late_fee < Decimal("0.00"):
            raise ValueError(f"Late fee cannot be negative: {self.late_fee}")
        expected_total = self.amount + self.late_fee
        if self.total_payable != expected_total:
            raise ValueError(
                f"Mathematical invariant breach: amount ({self.amount}) + late_fee ({self.late_fee}) "
                f"!= total_payable ({self.total_payable}) [expected: {expected_total}]"
            )
        return self


class GamifiedLedgerStats(BaseModel):
    """Gamified Ledger statistics for habit-tracking and streak survival."""
    clean_streak_days: int = Field(default=0, ge=0, description="Clean streak in days")
    total_xp: int = Field(default=0, ge=0, description="Total earned XP")
    level: int = Field(default=1, ge=1, description="Current level: 1 + total_xp // 500")
    total_settled: int = Field(default=0, ge=0, description="Lifetime total items settled")
    boss_fights_slayed: int = Field(default=0, ge=0, description="Lifetime overdue boss fights resolved")

    @model_validator(mode="after")
    def compute_level(self) -> "GamifiedLedgerStats":
        expected_level = 1 + (self.total_xp // 500)
        object.__setattr__(self, "level", expected_level)
        return self


class ReminderEvent(BaseModel):
    """Deterministic reminder event model for notification dispatch."""
    event_id: str = Field(..., min_length=1, description="Deterministic reminder event ID")
    item_id: str = Field(..., min_length=1, description="Associated LifeOpsItem ID")
    tier: str = Field(..., min_length=1, description="Escalation tier: T-180..T-1, OVERDUE")
    scheduled_for: datetime = Field(..., description="Scheduled timestamp")
    dispatched_at: Optional[datetime] = Field(default=None, description="Dispatch timestamp if sent")
    status: str = Field(default="PENDING", description="Reminder dispatch status")
    channel: str = Field(default="SLACK", description="Dispatch channel")
    dedup_hash: Optional[str] = Field(default=None, description="SHA-256 deduplication key")


class ExtractedMatchCandidate(BaseModel):
    """Candidate match extracted from iMessage or Email for reconciliation."""
    match_id: str = Field(..., min_length=1, description="Unique candidate ID")
    item_id: str = Field(..., min_length=1, description="Target LifeOpsItem ID")
    source: VerificationSource = Field(..., description="IMESSAGE_ONLY or EMAIL_ONLY")
    sender: str = Field(..., min_length=1, description="Sender handle or email address")
    amount: Decimal = Field(..., description="Parsed payment amount in Decimal")
    timestamp_utc: datetime = Field(..., description="Timestamp of transaction")
    raw_snippet: str = Field(..., description="Redacted raw message snippet")
    confidence: str = Field(default="HIGH", description="Confidence level: HIGH or AMBIGUOUS")
    is_statement: bool = Field(default=False, description="True if credit card statement generated")
    due_date: Optional[datetime] = Field(default=None, description="Extracted due date if statement")

    @field_validator("amount", mode="before")
    @classmethod
    def validate_amount(cls, v: Any) -> Decimal:
        return _parse_exact_decimal(v)


class EmailReceipt(BaseModel):
    """Canonical model for parsed financial/utility/tax email receipt."""
    receipt_id: str = Field(..., min_length=1, description="Deterministic unique identifier or dedup hash")
    sender: str = Field(..., min_length=1, description="Sender email address")
    recipient: Optional[str] = Field(default=None, description="Recipient account address (e.g. vtuli1990@gmail.com)")
    subject: str = Field(..., description="Email subject line")
    amount: Decimal = Field(..., description="Parsed payment or bill amount in INR Decimal")
    timestamp_utc: datetime = Field(..., description="Timestamp of receipt")
    proof_snippet: str = Field(..., description="Redacted snippet showing payment evidence")
    source_store: str = Field(default="APPLE_MAIL", description="Source store: APPLE_MAIL or OUTLOOK")
    dedup_hash: str = Field(..., description="SHA-256 hash for deduplication")
    account_tag: Literal["PERSONAL", "BUSINESS_ME", "BUSINESS_VQ"] = Field(
        default="PERSONAL",
        description="Account domain classification: PERSONAL vs BUSINESS_ME (Muscle Engineer) vs BUSINESS_VQ (Vanquish Nutrition)",
    )
    quarantined: bool = Field(
        default=False,
        description="True if quarantined to prevent business transactions from settling personal life_ops obligations",
    )

    @field_validator("amount", mode="before")
    @classmethod
    def validate_amount(cls, v: Any) -> Decimal:
        return _parse_exact_decimal(v)

    @model_validator(mode="after")
    def enforce_business_quarantine(self) -> "EmailReceipt":
        """Enforces three-tier quarantine: BUSINESS_ME and BUSINESS_VQ are always quarantined."""
        if self.account_tag in ("BUSINESS_ME", "BUSINESS_VQ") and not self.quarantined:
            object.__setattr__(self, "quarantined", True)
        return self
