from __future__ import annotations

from decimal import Decimal
from typing import Optional
from pydantic import AliasChoices, BaseModel, Field, field_validator


def _normalize_optional_trace_id(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


class BuyLeadItem(BaseModel):
    lead_id: str
    product_name: str
    city: str
    state: str
    quantity: int = Field(default=1)
    unit: str = Field(default="Piece")
    buyer_name: str = Field(default="")
    order_value: Optional[Decimal] = Field(default=None)
    age_minutes: Optional[Decimal] = Field(default=None)
    trace_id: Optional[str] = Field(default=None)

    @field_validator("trace_id")
    @classmethod
    def _clean_trace_id(cls, value: Optional[str]) -> Optional[str]:
        return _normalize_optional_trace_id(value)


class FilterResult(BaseModel):
    is_eligible: bool
    score: int
    quantity_score: int
    geo_score: int
    product_score: int
    reason: str
    trace_id: Optional[str] = Field(default=None)
    span_id: Optional[str] = Field(default=None)


class LeadSignalPayload(BaseModel):
    lead_id: str = Field(min_length=1)
    phone: str
    buyer_name: str
    query_text: str
    location: str
    deal_value_estimate: Decimal = Field(default=Decimal("0"))
    has_gst: bool = Field(default=False)
    is_verified_buyer: bool = Field(default=False)
    call_attempted: bool = Field(default=False)
    source: str = Field(default="indiamart")
    trace_id: Optional[str] = Field(default=None)

    @field_validator("lead_id")
    @classmethod
    def _strip_non_empty_lead_id(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("lead_id must not be empty")
        return stripped

    @field_validator("trace_id")
    @classmethod
    def _clean_trace_id(cls, value: Optional[str]) -> Optional[str]:
        return _normalize_optional_trace_id(value)


class LeadSinkRecord(BaseModel):
    glid: str = Field(min_length=1, validation_alias=AliasChoices("glid", "lead_id"))
    buyer_name: str = Field(min_length=1)
    phone: str = Field(default="")
    city: str = Field(default="")
    state: str = Field(default="")
    product_name: str = Field(default="")
    query_text: str = Field(default="")
    call_attempted: bool = Field(default=False)
    p_buy: Decimal = Field(default=Decimal("0"), ge=Decimal("0"), le=Decimal("1"))
    tier: str = Field(default="COLD")
    first_seen_at: Optional[str] = Field(default=None)
    served_at: Optional[str] = Field(default=None)
    trace_id: Optional[str] = Field(default=None)

    @field_validator("glid", "buyer_name")
    @classmethod
    def _strip_non_empty_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("field must not be empty")
        return stripped

    @field_validator("trace_id")
    @classmethod
    def _clean_trace_id(cls, value: Optional[str]) -> Optional[str]:
        return _normalize_optional_trace_id(value)


class ScoringResult(BaseModel):
    lead_id: str
    p_buy: Decimal
    deal_value: Decimal
    expected_revenue_score: Decimal
    tier: str
    routing_action: str
    positive_signals: list[str]
    negative_signals: list[str]
    call_attempted: bool = Field(default=False)
    store_detected: bool = Field(default=False)
    trace_id: Optional[str] = Field(default=None)
    span_id: Optional[str] = Field(default=None)
