"""Citadel Tier-0 executive slo.json budget enforcer."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from base.slo_budget import (
    SLOBudgetEnforcer as _BaseSLOBudgetEnforcer,
    SLOBudgetExceededError,
    SLOBudgetReport,
    SLOSpec,
    SLOTarget,
    SLOTargetEvaluation,
    load_slo_spec as _base_load_slo_spec,
)

DEFAULT_SLO_PATH = Path(__file__).resolve().parent / "slo.json"

METRIC_READONLY_URI = "citadel_readonly_uri_compliance_ratio"
METRIC_DIGEST_LATENCY_P95 = "citadel_digest_latency_p95_ms"

__all__ = [
    "DEFAULT_SLO_PATH",
    "METRIC_READONLY_URI",
    "METRIC_DIGEST_LATENCY_P95",
    "SLOTarget",
    "SLOSpec",
    "SLOTargetEvaluation",
    "SLOBudgetReport",
    "SLOBudgetExceededError",
    "load_slo_spec",
    "CitadelSLOBudgetEnforcer",
]


def load_slo_spec(slo_path: Optional[str | Path] = None) -> SLOSpec:
    path = Path(slo_path) if slo_path is not None else DEFAULT_SLO_PATH
    return _base_load_slo_spec(path)


class CitadelSLOBudgetEnforcer(_BaseSLOBudgetEnforcer):
    """Enforces services/citadel/slo.json read-only URI and digest latency budgets."""

    def __init__(
        self,
        slo_path: Optional[str | Path] = None,
        spec: Optional[SLOSpec] = None,
        latency_budget_ms: Optional[Decimal | int | str] = None,
    ) -> None:
        resolved_spec = spec if spec is not None else load_slo_spec(slo_path)
        super().__init__(spec=resolved_spec)
        self.latency_budget_ms = (
            Decimal(str(latency_budget_ms))
            if latency_budget_ms is not None
            else self.get_threshold_ms(METRIC_DIGEST_LATENCY_P95, Decimal("250"))
        )

    def record_readonly_uri_compliance(self, compliant: bool) -> None:
        self.record_event(METRIC_READONLY_URI, bool(compliant))

    def record_digest_latency(
        self,
        latency_ms: Any,
        threshold_ms: Any = None,
    ) -> bool:
        limit = self.latency_budget_ms if threshold_ms is None else threshold_ms
        return self.record_latency(
            METRIC_DIGEST_LATENCY_P95,
            latency_ms,
            threshold_ms=limit,
        )
