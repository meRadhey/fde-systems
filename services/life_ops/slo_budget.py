"""LifeOps Archetype B slo.json budget enforcer."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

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

METRIC_FSM_INTEGRITY = "life_ops_fsm_transition_ratio"
METRIC_ZERO_DRIFT_SCHEMA = "life_ops_pydantic_v2_schema_compliance"
METRIC_HERMETIC_TEST = "life_ops_hermetic_test_ratio"

__all__ = [
    "DEFAULT_SLO_PATH",
    "METRIC_FSM_INTEGRITY",
    "METRIC_ZERO_DRIFT_SCHEMA",
    "METRIC_HERMETIC_TEST",
    "SLOTarget",
    "SLOSpec",
    "SLOTargetEvaluation",
    "SLOBudgetReport",
    "SLOBudgetExceededError",
    "load_slo_spec",
    "LifeOpsSLOBudgetEnforcer",
]


def load_slo_spec(slo_path: Optional[str | Path] = None) -> SLOSpec:
    path = Path(slo_path) if slo_path is not None else DEFAULT_SLO_PATH
    return _base_load_slo_spec(path)


class LifeOpsSLOBudgetEnforcer(_BaseSLOBudgetEnforcer):
    """Enforces services/life_ops/slo.json FSM, schema, and hermetic budgets."""

    def __init__(
        self,
        slo_path: Optional[str | Path] = None,
        spec: Optional[SLOSpec] = None,
    ) -> None:
        resolved_spec = spec if spec is not None else load_slo_spec(slo_path)
        super().__init__(spec=resolved_spec)

    def record_fsm_transition(self, valid: bool) -> None:
        self.record_event(METRIC_FSM_INTEGRITY, bool(valid))

    def record_schema_compliance(self, valid: bool) -> None:
        self.record_event(METRIC_ZERO_DRIFT_SCHEMA, bool(valid))

    def record_hermetic_status(self, passed: bool) -> None:
        self.record_event(METRIC_HERMETIC_TEST, bool(passed))
