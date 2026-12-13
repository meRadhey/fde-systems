"""Strict Pydantic v2 schemas for the 24-Lock Hermetic Air-Gap Control Plane."""
from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IntentContract(_StrictModel):
    cl_id: str
    service: str
    change_type: Literal["FEAT", "FIX", "HARDEN", "HOTFIX", "PERF", "AUDIT", "DOCS"]
    allowed_paths: list[str] = Field(default_factory=list)
    tier2_human_gate: bool = False


class RedProofContract(_StrictModel):
    cl_id: str
    test_file: str
    test_sha256: str
    exit_code: Literal[1]
    summary: str = ""


class GateReceipt(_StrictModel):
    gate: str
    exit_code: Literal[0, 1, 2]
    result: Literal["PASSED", "FAILED", "FATAL_ABORT"]
    details: dict[str, Any] = Field(default_factory=dict)


class CostMatrix(_StrictModel):
    max_heal_budget_usd: float = 2.0
    spent_usd: float = 0.0

    def is_exhausted(self) -> bool:
        return self.spent_usd >= self.max_heal_budget_usd

    def exit_code_on_breach(self) -> Literal[0, 2]:
        return 2 if self.is_exhausted() else 0


class TopoNode(_StrictModel):
    layer: int
    path: str
    bytes: int
    sha256: str


class TopoAttestation(_StrictModel):
    cl_id: str = "CL_20261213_airgap24"
    root_sha256: str
    nodes: list[TopoNode]
