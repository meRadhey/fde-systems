"""Zero-bypass 4-Gate Monorepo Enforcer: CitC -> Bazel -> TAP -> Critique."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List


@dataclass(frozen=True)
class FourGateStatus:
    """Binary 0/1 state for the 4 Google-grade monorepo gates."""

    citc_isolated: bool
    bazel_visibility_ok: bool
    tap_exit_code: int
    critique_approved: bool


def enforce_four_gates(status: FourGateStatus) -> tuple[int, List[str]]:
    """Enforces CitC -> Bazel -> TAP -> Critique with zero bypass. Returns (0|1, reasons)."""
    reasons: List[str] = []
    if not status.citc_isolated:
        reasons.append("GATE_1_CITC_FAIL: Mutation outside isolated CitC worktree.")
    if not status.bazel_visibility_ok:
        reasons.append("GATE_2_BAZEL_FAIL: Hermetic visibility/deps violation.")
    if status.tap_exit_code != 0:
        reasons.append("GATE_3_TAP_FAIL: Hermetic TAP/PRESUBMIT returned Exit 1.")
    if not status.critique_approved:
        reasons.append("GATE_4_CRITIQUE_FAIL: Independent Critique verifier signoff missing.")
    return (0 if not reasons else 1), reasons
