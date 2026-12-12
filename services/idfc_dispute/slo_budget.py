"""IDFC Dispute Archetype C slo.json budget enforcer."""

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

METRIC_LEDGER_LINEAGE = "sha256_lineage_and_hash_chain_compliance"
METRIC_MATH_IDENTITY = "paise_accounting_zero_drift"
METRIC_FORENSIC_GATE = "forensic_gate_exit_0_ratio"

__all__ = [
    "DEFAULT_SLO_PATH",
    "METRIC_LEDGER_LINEAGE",
    "METRIC_MATH_IDENTITY",
    "METRIC_FORENSIC_GATE",
    "SLOTarget",
    "SLOSpec",
    "SLOTargetEvaluation",
    "SLOBudgetReport",
    "SLOBudgetExceededError",
    "load_slo_spec",
    "IDFCDisputeSLOBudgetEnforcer",
]


def load_slo_spec(slo_path: Optional[str | Path] = None) -> SLOSpec:
    path = Path(slo_path) if slo_path is not None else DEFAULT_SLO_PATH
    return _base_load_slo_spec(path)


class IDFCDisputeSLOBudgetEnforcer(_BaseSLOBudgetEnforcer):
    """Enforces services/idfc_dispute/slo.json lineage, paise identity, and gate budgets."""

    def __init__(
        self,
        slo_path: Optional[str | Path] = None,
        spec: Optional[SLOSpec] = None,
    ) -> None:
        resolved_spec = spec if spec is not None else load_slo_spec(slo_path)
        super().__init__(spec=resolved_spec)

    def record_ledger_lineage_integrity(self, valid: bool) -> None:
        self.record_event(METRIC_LEDGER_LINEAGE, bool(valid))

    def record_mathematical_identity(self, valid: bool) -> None:
        self.record_event(METRIC_MATH_IDENTITY, bool(valid))

    def record_forensic_gate_pass(self, passed: bool) -> None:
        self.record_event(METRIC_FORENSIC_GATE, bool(passed))
