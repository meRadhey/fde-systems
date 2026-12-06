from __future__ import annotations

import contextlib
from decimal import Decimal
import re
import time
from typing import Any, Optional

from pydantic import ValidationError

from util.dapper import SpanRecorder, TraceContext
from .models import LeadSignalPayload, ScoringResult
from .slo_budget import SLOBudgetEnforcer


class IntentScorer:
    HIGH_INTENT_KEYWORDS = [
        "urgent", "today", "immediate", "ready stock", "gst invoice", 
        "box", "carton", "pieces", "bulk", "transport", "quotation", "commercial"
    ]
    COMMERCIAL_BUYER_NAMES = [
        "pharma", "nutrition", "house", "store", "supplements", "chemist", "trader", "enterprise"
    ]
    JUNK_KEYWORDS = [
        "free", "sample only", "student", "college", "job", "price list only", "timepass", "single stripe"
    ]

    @classmethod
    def score(
        cls,
        lead: LeadSignalPayload | dict[str, Any],
        trace_context: Optional[TraceContext] = None,
        trace_id: Optional[str] = None,
        recorder: Optional[SpanRecorder] = None,
        slo_enforcer: Optional[SLOBudgetEnforcer] = None,
    ) -> ScoringResult:
        t0 = time.perf_counter()
        if not isinstance(lead, LeadSignalPayload):
            try:
                lead = LeadSignalPayload.model_validate(lead)
            except ValidationError:
                if slo_enforcer is not None:
                    slo_enforcer.record_schema_validation(False)
                raise

        if slo_enforcer is not None:
            slo_enforcer.record_schema_validation(True)

        resolved_trace_id = (
            (trace_context.trace_id if trace_context is not None else None)
            or (trace_id.strip() if isinstance(trace_id, str) and trace_id.strip() else None)
            or lead.trace_id
        )

        span_cm = (
            recorder.start_span(
                service="botmart",
                operation="intent_scorer.score",
                parent=trace_context,
                trace_id=resolved_trace_id,
                tags={"lead_id": lead.lead_id},
            )
            if recorder is not None
            else contextlib.nullcontext(
                trace_context.child_context(
                    service="botmart",
                    operation="intent_scorer.score",
                )
                if trace_context is not None
                else TraceContext.root(
                    service="botmart",
                    operation="intent_scorer.score",
                    trace_id=resolved_trace_id,
                )
            )
        )

        try:
            with span_cm as span_ctx:
                return cls._score_validated(lead, span_ctx)
        finally:
            if slo_enforcer is not None:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                slo_enforcer.record_scoring_latency(elapsed_ms)

    @classmethod
    def _score_validated(
        cls,
        lead: LeadSignalPayload,
        span_ctx: TraceContext,
    ) -> ScoringResult:
        base_p = Decimal("0.20")
        positives = []
        negatives = []

        if lead.call_attempted:
            base_p += Decimal("0.40")
            positives.append("CALL_ATTEMPTED (+0.40)")

        if lead.has_gst:
            base_p += Decimal("0.25")
            positives.append("GST_VERIFIED (+0.25)")

        buyer_lower = lead.buyer_name.lower()
        store_detected = any(w in buyer_lower for w in cls.COMMERCIAL_BUYER_NAMES)
        if store_detected:
            base_p += Decimal("0.25")
            positives.append("COMMERCIAL_BUYER_NAME (+0.25)")

        if lead.is_verified_buyer:
            base_p += Decimal("0.15")
            positives.append("PLATFORM_VERIFIED (+0.15)")

        qty_match = re.search(r"\b(\d+)\s*(?:pcs|piece|pieces|box|boxes|units|kg|vials|strips)\b", lead.query_text, re.IGNORECASE)
        if qty_match:
            qty = int(qty_match.group(1))
            if qty >= 20:
                base_p += Decimal("0.25")
                positives.append(f"HIGH_QTY_{qty} (+0.25)")
            elif qty >= 5:
                base_p += Decimal("0.15")
                positives.append(f"MED_QTY_{qty} (+0.15)")

        query_lower = lead.query_text.lower()
        for kw in cls.HIGH_INTENT_KEYWORDS:
            if kw in query_lower:
                base_p += Decimal("0.08")
                positives.append(f"KEYWORD_{kw.upper()} (+0.08)")
                break

        for kw in cls.JUNK_KEYWORDS:
            if kw in query_lower:
                base_p -= Decimal("0.40")
                negatives.append(f"JUNK_PENALTY_{kw.upper()} (-0.40)")
                break

        p_buy = max(Decimal("0.01"), min(Decimal("0.99"), round(base_p, 2)))
        expected_score = round(p_buy * lead.deal_value_estimate, 2)

        if p_buy >= Decimal("0.70") or lead.call_attempted:
            tier = "VIP"
            routing = "ROUTE_VIP_WHOLESALE_AND_CALL_FAST_LANE"
        elif p_buy >= Decimal("0.35"):
            tier = "CATALOG"
            routing = "ROUTE_STANDARD_B2C_CATALOG"
        else:
            tier = "COLD"
            routing = "ROUTE_STRICT_MOQ_FILTER"

        return ScoringResult(
            lead_id=lead.lead_id,
            p_buy=p_buy,
            deal_value=lead.deal_value_estimate,
            expected_revenue_score=expected_score,
            tier=tier,
            routing_action=routing,
            positive_signals=positives,
            negative_signals=negatives,
            call_attempted=lead.call_attempted,
            store_detected=store_detected,
            trace_id=span_ctx.trace_id,
            span_id=span_ctx.span_id,
        )

    @classmethod
    def score_lead(
        cls,
        lead: Any,
        trace_context: Optional[TraceContext] = None,
        trace_id: Optional[str] = None,
        recorder: Optional[SpanRecorder] = None,
        slo_enforcer: Optional[SLOBudgetEnforcer] = None,
    ) -> ScoringResult:
        if isinstance(lead, LeadSignalPayload):
            return cls.score(
                lead,
                trace_context=trace_context,
                trace_id=trace_id,
                recorder=recorder,
                slo_enforcer=slo_enforcer,
            )

        if hasattr(lead, "contact_glid"):
            buyer_name = str(getattr(lead, "buyer_name", "") or "there")
            prod_name = str(getattr(lead, "prod_name", "") or "")
            query_text = str(getattr(lead, "query_text", "") or prod_name)
            city = str(getattr(lead, "city", ""))
            state = str(getattr(lead, "state", ""))
            location = f"{city}, {state}".strip(", ")
            phone = str(getattr(lead, "contact_mobile", ""))
            call_attempted = bool(getattr(lead, "call_attempted", False))
            has_gst = bool(getattr(lead, "has_gst", False))
            raw_deal = getattr(lead, "deal_value_estimate", 0) or 0
            deal_value = raw_deal if isinstance(raw_deal, Decimal) else Decimal(str(raw_deal))
            lead_trace = getattr(lead, "trace_id", None)
            payload = LeadSignalPayload(
                lead_id=str(lead.contact_glid),
                phone=phone,
                buyer_name=buyer_name,
                query_text=query_text,
                location=location,
                deal_value_estimate=deal_value,
                has_gst=has_gst,
                call_attempted=call_attempted,
                trace_id=lead_trace if isinstance(lead_trace, str) else None,
            )
            return cls.score(
                payload,
                trace_context=trace_context,
                trace_id=trace_id,
                recorder=recorder,
                slo_enforcer=slo_enforcer,
            )

        if isinstance(lead, dict):
            try:
                validated = LeadSignalPayload.model_validate(lead)
            except ValidationError:
                if slo_enforcer is not None:
                    slo_enforcer.record_schema_validation(False)
                raise
            return cls.score(
                validated,
                trace_context=trace_context,
                trace_id=trace_id,
                recorder=recorder,
                slo_enforcer=slo_enforcer,
            )

        return cls.score(
            lead,
            trace_context=trace_context,
            trace_id=trace_id,
            recorder=recorder,
            slo_enforcer=slo_enforcer,
        )
