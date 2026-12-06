from __future__ import annotations

import contextlib
import re
from typing import Optional, Set, List, Any

from pydantic import ValidationError

from util.dapper import SpanRecorder, TraceContext
from .models import BuyLeadItem, FilterResult
from .slo_budget import SLOBudgetEnforcer

BLACKLIST_CITIES = {
    "delhi",
    "gurugram",
    "gurgaon",
    "noida",
    "faridabad",
    "ghaziabad",
    "sonipat",
    "rohtak",
    "hapur",
    "modinagar",
    "loni",
    "dadri",
    "greater noida",
    "palwal",
    "bulandshahr",
    "meerut",
    "muzaffarnagar",
    "bhiwadi",
    "mathura",
    "morena",
}

TARGET_KEYWORDS = [
    "mephentermine",
    "termin",
    "amp",
    "oxyboost",
    "monster pump",
    "anavar",
    "oxandrolone",
    "sustanon",
    "testosterone",
    "clenbuterol",
    "peptide",
    "hgh",
    "somatropin",
    "d-bol",
    "methandienone",
    "protein",
    "pre workout",
    "stanozolol",
    "trenbolone",
]

JUNK_KEYWORDS = [
    "herbal juice",
    "sildenafil",
    "ferric",
    "dydrogesterone",
    "erythropoietin",
    "human chorionic",
]


class BuyLeadFilter:
    def __init__(
        self,
        blacklist_cities: Optional[Set[str]] = None,
        target_keywords: Optional[List[str]] = None,
        max_age_minutes: float = 30.0,
        slo_enforcer: Optional[SLOBudgetEnforcer] = None,
    ) -> None:
        self.blacklist_cities = blacklist_cities or BLACKLIST_CITIES
        self.target_keywords = target_keywords or TARGET_KEYWORDS
        self.max_age_minutes = max_age_minutes
        self.slo_enforcer = slo_enforcer

    def evaluate(
        self,
        item: Any,
        trace_context: Optional[TraceContext] = None,
        trace_id: Optional[str] = None,
        recorder: Optional[SpanRecorder] = None,
        slo_enforcer: Optional[SLOBudgetEnforcer] = None,
    ) -> FilterResult:
        active_enforcer = slo_enforcer if slo_enforcer is not None else self.slo_enforcer
        if isinstance(item, dict):
            try:
                item = BuyLeadItem.model_validate(item)
            except ValidationError:
                if active_enforcer is not None:
                    active_enforcer.record_schema_validation(False)
                raise
        elif not isinstance(item, BuyLeadItem):
            try:
                item = BuyLeadItem.model_validate(item)
            except ValidationError:
                if active_enforcer is not None:
                    active_enforcer.record_schema_validation(False)
                raise

        if active_enforcer is not None:
            active_enforcer.record_schema_validation(True)
            active_enforcer.record_freshness(item.age_minutes, self.max_age_minutes)

        resolved_trace_id = (
            (trace_context.trace_id if trace_context is not None else None)
            or (trace_id.strip() if isinstance(trace_id, str) and trace_id.strip() else None)
            or item.trace_id
        )

        span_cm = (
            recorder.start_span(
                service="botmart",
                operation="buylead_filter.evaluate",
                parent=trace_context,
                trace_id=resolved_trace_id,
                tags={"lead_id": item.lead_id},
            )
            if recorder is not None
            else contextlib.nullcontext(
                trace_context.child_context(
                    service="botmart",
                    operation="buylead_filter.evaluate",
                )
                if trace_context is not None
                else TraceContext.root(
                    service="botmart",
                    operation="buylead_filter.evaluate",
                    trace_id=resolved_trace_id,
                )
            )
        )

        with span_cm as span_ctx:
            return self._evaluate_validated(item, span_ctx)

    def _evaluate_validated(self, item: BuyLeadItem, span_ctx: TraceContext) -> FilterResult:
        city_lower = (item.city or "").strip().lower()
        prod_lower = (item.product_name or "").strip().lower()

        # 1. Geo Blacklist Check (Exact Word Boundaries)
        if any(re.search(r"\b" + re.escape(b_city) + r"\b", city_lower) for b_city in self.blacklist_cities):
            return FilterResult(
                is_eligible=False,
                score=0,
                quantity_score=0,
                geo_score=0,
                product_score=0,
                reason=f"blacklisted_location: {item.city}",
                trace_id=span_ctx.trace_id,
                span_id=span_ctx.span_id,
            )

        # 2. Freshness Gate Check (Max 30 Minutes)
        if item.age_minutes is not None and item.age_minutes > self.max_age_minutes:
            return FilterResult(
                is_eligible=False,
                score=0,
                quantity_score=0,
                geo_score=0,
                product_score=0,
                reason=f"stale_lead: {item.age_minutes:.1f}m > {self.max_age_minutes}m",
                trace_id=span_ctx.trace_id,
                span_id=span_ctx.span_id,
            )

        # 3. Product Keyword Check
        if any(junk in prod_lower for junk in JUNK_KEYWORDS):
            return FilterResult(
                is_eligible=False,
                score=0,
                quantity_score=0,
                geo_score=0,
                product_score=0,
                reason=f"non_target_product: {item.product_name}",
                trace_id=span_ctx.trace_id,
                span_id=span_ctx.span_id,
            )

        product_matched = any(kw in prod_lower for kw in self.target_keywords)
        if not product_matched:
            return FilterResult(
                is_eligible=False,
                score=0,
                quantity_score=0,
                geo_score=0,
                product_score=0,
                reason=f"non_target_product: {item.product_name}",
                trace_id=span_ctx.trace_id,
                span_id=span_ctx.span_id,
            )

        # 4. Geo Scoring
        geo_score = 85

        # 5. Quantity Scoring (Retail / Semi-Bulk 1 to 20 pcs ideal)
        qty = item.quantity
        if 1 <= qty <= 20:
            quantity_score = 95
        elif 21 <= qty <= 50:
            quantity_score = 85
        elif qty > 50:
            quantity_score = 60
        else:
            quantity_score = 50

        freshness_score = 100 if (item.age_minutes is None or item.age_minutes <= 15) else 80

        total_score = int(geo_score * 0.35 + quantity_score * 0.35 + freshness_score * 0.30)

        return FilterResult(
            is_eligible=True,
            score=total_score,
            quantity_score=quantity_score,
            geo_score=geo_score,
            product_score=100,
            reason="passed_filter",
            trace_id=span_ctx.trace_id,
            span_id=span_ctx.span_id,
        )
