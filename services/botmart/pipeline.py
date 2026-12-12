from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

from pydantic import BaseModel, ValidationError

from util.dapper import SpanRecorder, TraceContext
from .buylead_filter import BuyLeadFilter
from .intent_scorer import IntentScorer
from .lead_sink import SQLiteLeadSink
from .models import BuyLeadItem, FilterResult, LeadSignalPayload, LeadSinkRecord, ScoringResult
from .slo_budget import SLOBudgetEnforcer, SLOBudgetExceededError, SLOBudgetReport


class PipelineResult(BaseModel):
    trace_id: str
    filter_result: FilterResult
    scoring_result: Optional[ScoringResult] = None
    persisted: bool = False
    slo_report: SLOBudgetReport


class BotmartPipeline:
    """End-to-end buylead_filter -> intent_scorer -> lead_sink pipeline with Dapper & SLO enforcement."""

    def __init__(
        self,
        filter_engine: Optional[BuyLeadFilter] = None,
        sink: Optional[SQLiteLeadSink] = None,
        slo_enforcer: Optional[SLOBudgetEnforcer] = None,
        recorder: Optional[SpanRecorder] = None,
    ) -> None:
        self.slo_enforcer = slo_enforcer if slo_enforcer is not None else SLOBudgetEnforcer()
        self.filter_engine = (
            filter_engine
            if filter_engine is not None
            else BuyLeadFilter(slo_enforcer=self.slo_enforcer)
        )
        self.sink = sink
        self.recorder = recorder if recorder is not None else SpanRecorder()

    def process_lead(
        self,
        buy_lead: BuyLeadItem | dict[str, Any],
        signal_payload: Optional[LeadSignalPayload | dict[str, Any]] = None,
        trace_context: Optional[TraceContext] = None,
        trace_id: Optional[str] = None,
        enforce_slo: bool = True,
    ) -> PipelineResult:
        try:
            validated_lead = (
                buy_lead
                if isinstance(buy_lead, BuyLeadItem)
                else BuyLeadItem.model_validate(buy_lead)
            )
        except ValidationError:
            self.slo_enforcer.record_schema_validation(False)
            if enforce_slo:
                self.slo_enforcer.enforce(fail_on_breach=True, trace_id=trace_id)
            raise

        resolved_tid = (
            (trace_context.trace_id if trace_context is not None else None)
            or (trace_id.strip() if isinstance(trace_id, str) and trace_id.strip() else None)
            or validated_lead.trace_id
        )

        with self.recorder.start_span(
            service="botmart",
            operation="botmart_pipeline.process_lead",
            parent=trace_context,
            trace_id=resolved_tid,
            tags={"lead_id": validated_lead.lead_id},
        ) as root_ctx:
            filter_res = self.filter_engine.evaluate(
                validated_lead,
                trace_context=root_ctx,
                recorder=self.recorder,
                slo_enforcer=self.slo_enforcer,
            )

            scoring_res: Optional[ScoringResult] = None
            persisted = False

            if filter_res.is_eligible:
                if signal_payload is None:
                    location = f"{validated_lead.city}, {validated_lead.state}".strip(", ")
                    signal_obj = LeadSignalPayload(
                        lead_id=validated_lead.lead_id,
                        phone="",
                        buyer_name=validated_lead.buyer_name or "Buyer",
                        query_text=f"{validated_lead.quantity} {validated_lead.unit} {validated_lead.product_name}",
                        location=location,
                        deal_value_estimate=validated_lead.order_value or Decimal("0"),
                        trace_id=root_ctx.trace_id,
                    )
                elif isinstance(signal_payload, LeadSignalPayload):
                    signal_obj = signal_payload.model_copy(update={"trace_id": root_ctx.trace_id})
                else:
                    try:
                        signal_obj = LeadSignalPayload.model_validate(
                            {**signal_payload, "trace_id": root_ctx.trace_id}
                        )
                    except ValidationError:
                        self.slo_enforcer.record_schema_validation(False)
                        if enforce_slo:
                            self.slo_enforcer.enforce(
                                fail_on_breach=True, trace_id=root_ctx.trace_id
                            )
                        raise

                scoring_res = IntentScorer.score(
                    signal_obj,
                    trace_context=root_ctx,
                    recorder=self.recorder,
                    slo_enforcer=self.slo_enforcer,
                )

                if self.sink is not None:
                    sink_record = LeadSinkRecord(
                        glid=validated_lead.lead_id,
                        buyer_name=signal_obj.buyer_name or "Buyer",
                        phone=signal_obj.phone,
                        city=validated_lead.city,
                        state=validated_lead.state,
                        product_name=validated_lead.product_name,
                        query_text=signal_obj.query_text,
                        call_attempted=scoring_res.call_attempted,
                        p_buy=scoring_res.p_buy,
                        tier=scoring_res.tier,
                        trace_id=root_ctx.trace_id,
                    )
                    persisted = self.sink.insert_lead(
                        sink_record,
                        trace_context=root_ctx,
                        recorder=self.recorder,
                        slo_enforcer=self.slo_enforcer,
                    )

            slo_report = self.slo_enforcer.enforce(
                fail_on_breach=enforce_slo,
                trace_id=root_ctx.trace_id,
            )
            return PipelineResult(
                trace_id=root_ctx.trace_id,
                filter_result=filter_res,
                scoring_result=scoring_res,
                persisted=persisted,
                slo_report=slo_report,
            )

    def execute_with_exit_code(
        self,
        buy_lead: BuyLeadItem | dict[str, Any],
        signal_payload: Optional[LeadSignalPayload | dict[str, Any]] = None,
        trace_context: Optional[TraceContext] = None,
        trace_id: Optional[str] = None,
    ) -> tuple[int, Optional[PipelineResult], SLOBudgetReport]:
        """Executes pipeline with fail-closed slo.json enforcement and POSIX exit code."""
        try:
            result = self.process_lead(
                buy_lead=buy_lead,
                signal_payload=signal_payload,
                trace_context=trace_context,
                trace_id=trace_id,
                enforce_slo=True,
            )
            return result.slo_report.exit_code, result, result.slo_report
        except SLOBudgetExceededError as exc:
            return 1, None, exc.report
        except ValidationError:
            report = self.slo_enforcer.evaluate(trace_id=trace_id)
            return 2, None, report
