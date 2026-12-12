"""Shared deterministic SLO budget parser & fail-closed enforcer."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field, model_validator


def _to_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


class SLOTarget(BaseModel):
    name: str = Field(min_length=1)
    metric: str = Field(min_length=1)
    target_percent: Decimal = Field(ge=Decimal("0"), le=Decimal("100"))
    window_days: int = Field(gt=0)
    description: str = Field(default="")
    threshold_ms: Optional[Decimal] = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def _normalize_legacy_target(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        if "target_percent" not in normalized and "target" in normalized:
            raw_target = _to_decimal(normalized["target"])
            metric_name = str(normalized.get("metric") or normalized.get("name") or "")
            if metric_name.endswith("_ms"):
                normalized.setdefault("threshold_ms", raw_target)
                default_pct = Decimal("99.0") if "p99" in metric_name else Decimal("95.0")
                normalized["target_percent"] = default_pct
            elif raw_target <= Decimal("1"):
                normalized["target_percent"] = (raw_target * Decimal("100")).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
            else:
                normalized["target_percent"] = raw_target
        return normalized


class SLOSpec(BaseModel):
    service: str = Field(min_length=1)
    version: str = Field(default="1.0.0", min_length=1)
    slo_targets: list[SLOTarget] = Field(min_length=1)
    archetype: str = Field(default="")
    tier: str = Field(default="")

    @model_validator(mode="before")
    @classmethod
    def _normalize_slos_key(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        if "slo_targets" not in normalized and "slos" in normalized:
            normalized["slo_targets"] = normalized["slos"]
        return normalized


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
    exit_code: int = Field(default=0)
    breached_slos: list[str]
    evaluations: list[SLOTargetEvaluation]
    trace_id: Optional[str] = None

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


def load_slo_spec(slo_path: str | Path) -> SLOSpec:
    path = Path(slo_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    return SLOSpec.model_validate(payload)


class SLOBudgetEnforcer:
    """Deterministic error-budget enforcer backed by a service slo.json spec."""

    def __init__(
        self,
        slo_path: Optional[str | Path] = None,
        spec: Optional[SLOSpec] = None,
    ) -> None:
        if spec is not None:
            self.spec = spec
        elif slo_path is not None:
            self.spec = load_slo_spec(slo_path)
        else:
            raise ValueError("Either slo_path or spec must be provided to SLOBudgetEnforcer.")
        self._counts: Dict[str, list[int]] = {}
        self._alias_to_metric: Dict[str, str] = {}
        self._thresholds_ms: Dict[str, Decimal] = {}
        for target in self.spec.slo_targets:
            self._counts[target.metric] = [0, 0]  # [good_events, total_events]
            self._alias_to_metric[target.metric] = target.metric
            self._alias_to_metric[target.name] = target.metric
            if target.threshold_ms is not None:
                self._thresholds_ms[target.metric] = target.threshold_ms

    def reset(self) -> None:
        for metric in self._counts:
            self._counts[metric] = [0, 0]

    def get_threshold_ms(
        self,
        metric_or_name: str,
        default_ms: Decimal | int | str = Decimal("200"),
    ) -> Decimal:
        metric = self._alias_to_metric.get(metric_or_name, metric_or_name)
        return self._thresholds_ms.get(metric, _to_decimal(default_ms))

    def record_event(self, metric_or_name: str, is_good: bool) -> None:
        metric = self._alias_to_metric.get(metric_or_name, metric_or_name)
        if metric not in self._counts:
            self._counts[metric] = [0, 0]
        self._counts[metric][1] += 1
        if is_good:
            self._counts[metric][0] += 1

    def record_latency(
        self,
        metric_or_name: str,
        latency_ms: Any,
        threshold_ms: Any = None,
    ) -> bool:
        metric = self._alias_to_metric.get(metric_or_name, metric_or_name)
        limit = (
            _to_decimal(threshold_ms)
            if threshold_ms is not None
            else self.get_threshold_ms(metric, Decimal("200"))
        )
        lat_dec = _to_decimal(latency_ms)
        within_sla = Decimal("0") <= lat_dec <= limit
        self.record_event(metric, within_sla)
        return within_sla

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
            exit_code=0 if compliant else 1,
            breached_slos=breached,
            evaluations=evaluations,
            trace_id=trace_id,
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
