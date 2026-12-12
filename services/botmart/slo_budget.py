from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
from typing import Dict, Optional

from pydantic import BaseModel, Field, model_validator

from util.dapper import SpanRecorder

DEFAULT_SLO_PATH = Path(__file__).resolve().parent / "slo.json"

METRIC_SCHEMA_VALIDATION = "botmart_pydantic_v2_validation_ratio"
METRIC_FRESHNESS_SLA = "botmart_lead_freshness_under_30m_ratio"
METRIC_SCORING_LATENCY_P95 = "botmart_intent_scoring_p95_ms"


class SLOTarget(BaseModel):
    name: str = Field(min_length=1)
    metric: str = Field(min_length=1)
    target_percent: Decimal = Field(ge=Decimal("0"), le=Decimal("100"))
    window_days: int = Field(gt=0)
    description: str = Field(default="")


class SLOSpec(BaseModel):
    service: str = Field(min_length=1)
    version: str = Field(min_length=1)
    slo_targets: list[SLOTarget] = Field(min_length=1)
    archetype: str = Field(default="")


class SLOTargetEvaluation(BaseModel):
    name: str
    metric: str
    target_percent: Decimal
    achieved_percent: Decimal
    total_events: int
    good_events: int
    bad_events: int
    error_budget_percent: Decimal
    error_budget_consumed_percent: Decimal
    budget_remaining_percent: Decimal
    within_budget: bool


class SLOBudgetReport(BaseModel):
    service: str
    version: str
    compliant: bool
    breached_slos: list[str]
    evaluations: list[SLOTargetEvaluation]
    trace_id: Optional[str] = None
    exit_code: int = Field(default=0)

    @model_validator(mode="after")
    def _sync_exit_code(self) -> "SLOBudgetReport":
        self.exit_code = 0 if self.compliant else 1
        return self


class SLOBudgetExceededError(RuntimeError):
    """Raised when one or more slo.json error budgets are breached."""

    def __init__(self, report: SLOBudgetReport) -> None:
        self.report = report
        self.exit_code = 1
        details = ", ".join(
            f"{ev.name}({ev.achieved_percent}% < {ev.target_percent}%)"
            for ev in report.evaluations
            if not ev.within_budget
        )
        super().__init__(f"SLO error budget exceeded for {report.service}: {details}")


def load_slo_spec(slo_path: Optional[str | Path] = None) -> SLOSpec:
    path = Path(slo_path) if slo_path is not None else DEFAULT_SLO_PATH
    payload = json.loads(path.read_text(encoding="utf-8"))
    return SLOSpec.model_validate(payload)


class SLOBudgetEnforcer:
    """Enforces services/botmart/slo.json targets and error budgets deterministically."""

    def __init__(
        self,
        slo_path: Optional[str | Path] = None,
        spec: Optional[SLOSpec] = None,
        freshness_window_minutes: float = 30.0,
        latency_budget_ms: float = 200.0,
    ) -> None:
        self.spec = spec if spec is not None else load_slo_spec(slo_path)
        self.freshness_window_minutes = Decimal(str(freshness_window_minutes))
        self.latency_budget_ms = float(latency_budget_ms)
        self._counts: Dict[str, list[int]] = {}
        self._alias_to_metric: Dict[str, str] = {}
        for target in self.spec.slo_targets:
            self._counts[target.metric] = [0, 0]  # [good_events, total_events]
            self._alias_to_metric[target.metric] = target.metric
            self._alias_to_metric[target.name] = target.metric

    def reset(self) -> None:
        for metric in self._counts:
            self._counts[metric] = [0, 0]

    def record_event(self, metric_or_name: str, is_good: bool) -> None:
        metric = self._alias_to_metric.get(metric_or_name, metric_or_name)
        if metric not in self._counts:
            self._counts[metric] = [0, 0]
        self._counts[metric][1] += 1
        if is_good:
            self._counts[metric][0] += 1

    def record_schema_validation(self, valid: bool) -> None:
        self.record_event(METRIC_SCHEMA_VALIDATION, bool(valid))

    def record_freshness(
        self,
        age_minutes: Optional[Decimal | float],
        max_age_minutes: Optional[float] = None,
    ) -> bool:
        limit = (
            Decimal(str(max_age_minutes))
            if max_age_minutes is not None
            else self.freshness_window_minutes
        )
        if age_minutes is None:
            is_fresh = True
        else:
            age_dec = age_minutes if isinstance(age_minutes, Decimal) else Decimal(str(age_minutes))
            is_fresh = age_dec <= limit
        self.record_event(METRIC_FRESHNESS_SLA, is_fresh)
        return is_fresh

    def record_scoring_latency(
        self,
        latency_ms: float,
        threshold_ms: Optional[float] = None,
    ) -> bool:
        limit = self.latency_budget_ms if threshold_ms is None else float(threshold_ms)
        within_sla = 0.0 <= float(latency_ms) <= limit
        self.record_event(METRIC_SCORING_LATENCY_P95, within_sla)
        return within_sla

    def ingest_spans(
        self,
        recorder: SpanRecorder,
        operation: str = "intent_scorer.score",
        threshold_ms: Optional[float] = None,
    ) -> int:
        ingested = 0
        for trace_id in recorder.trace_ids():
            for span in recorder.get_trace(trace_id):
                if span.operation == operation:
                    self.record_scoring_latency(span.latency_ms, threshold_ms=threshold_ms)
                    ingested += 1
        return ingested

    def evaluate(self, trace_id: Optional[str] = None) -> SLOBudgetReport:
        evaluations: list[SLOTargetEvaluation] = []
        breached: list[str] = []

        for target in self.spec.slo_targets:
            good, total = self._counts.get(target.metric, [0, 0])
            bad = total - good
            error_budget = (Decimal("100.00") - target.target_percent).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )

            if total == 0:
                achieved = Decimal("100.00")
                consumed = Decimal("0.00")
                remaining = Decimal("100.00")
                within_budget = True
            else:
                achieved = (
                    (Decimal(good) * Decimal("100")) / Decimal(total)
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                within_budget = Decimal(good) * Decimal("100") >= target.target_percent * Decimal(total)

                if error_budget <= Decimal("0.00"):
                    consumed = Decimal("0.00") if bad == 0 else Decimal("100.00")
                    remaining = Decimal("100.00") if bad == 0 else Decimal("0.00")
                else:
                    bad_pct = (Decimal(bad) * Decimal("100")) / Decimal(total)
                    raw_consumed = (
                        (bad_pct * Decimal("100")) / error_budget
                    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    consumed = min(Decimal("100.00"), raw_consumed)
                    remaining = max(
                        Decimal("0.00"),
                        (Decimal("100.00") - raw_consumed).quantize(
                            Decimal("0.01"), rounding=ROUND_HALF_UP
                        ),
                    )

            if not within_budget:
                breached.append(target.name)

            evaluations.append(
                SLOTargetEvaluation(
                    name=target.name,
                    metric=target.metric,
                    target_percent=target.target_percent,
                    achieved_percent=achieved,
                    total_events=total,
                    good_events=good,
                    bad_events=bad,
                    error_budget_percent=error_budget,
                    error_budget_consumed_percent=consumed,
                    budget_remaining_percent=remaining,
                    within_budget=within_budget,
                )
            )

        compliant = len(breached) == 0
        return SLOBudgetReport(
            service=self.spec.service,
            version=self.spec.version,
            compliant=compliant,
            breached_slos=breached,
            evaluations=evaluations,
            trace_id=trace_id,
            exit_code=0 if compliant else 1,
        )

    def enforce(
        self,
        fail_on_breach: bool = True,
        trace_id: Optional[str] = None,
    ) -> SLOBudgetReport:
        report = self.evaluate(trace_id=trace_id)
        if fail_on_breach and not report.compliant:
            raise SLOBudgetExceededError(report)
        return report
