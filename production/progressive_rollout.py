#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Progressive Rollout Controller (1% -> 5% -> 25% -> 100%) for FDE-Systems.

Drives traffic shifting across stages ("1%", "5%", "25%", "100%"), advancing
only when production.canary_metrics is green and triggering
production.rollback_controller immediately upon error spike or N-1 breach.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

from production.canary_metrics import CanaryVerdictReport, evaluate_canary
from production.rollback_controller import RollbackGateReport, evaluate_rollback_gate

PROGRESSIVE_STAGES: Tuple[str, ...] = ("1%", "5%", "25%", "100%")
STAGE_TRAFFIC_PCT: Dict[str, int] = {
    "0%": 0,
    "1%": 1,
    "5%": 5,
    "25%": 25,
    "100%": 100,
}
NEXT_PROGRESSIVE_STAGE: Dict[str, str] = {
    "1%": "5%",
    "5%": "25%",
    "25%": "100%",
    "100%": "COMPLETED",
}


@dataclass(frozen=True)
class RolloutStageTransition:
    """Single traffic-shift state machine transition record."""

    stage: str
    next_stage: str
    traffic_pct: int
    canary_passed: bool
    canary_score: float
    decision: str  # "PROMOTED" | "COMPLETED" | "ROLLED_BACK" | "ABORTED"
    critical_failures: List[str] = field(default_factory=list)
    details: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class ProgressiveRolloutReport:
    """End-to-end progressive rollout verdict and transition ledger."""

    service: str
    current_release: str
    target_release: str
    final_stage: str
    final_traffic_pct: int
    status: str  # "COMPLETED" | "ROLLED_BACK" | "ABORTED"
    rollback_triggered: bool
    rollback_report: Optional[Dict[str, Any]]
    transitions: List[RolloutStageTransition]
    passed: bool
    exit_code: int
    details: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


MetricProvider = Callable[[str], Dict[str, Dict[str, Any]]]


class ProgressiveRolloutController:
    """State machine shifting traffic 1% -> 5% -> 25% -> 100% with auto-rollback."""

    def __init__(self, pass_threshold: float = 90.0) -> None:
        if pass_threshold <= 0.0 or pass_threshold > 100.0:
            raise ValueError(f"pass_threshold must be in (0, 100]: {pass_threshold}")
        self.pass_threshold = pass_threshold

    def run(
        self,
        service: str,
        current_release: str,
        target_release: str,
        stage_metrics: Dict[str, Dict[str, Dict[str, Any]]] | MetricProvider,
        release_ledger: List[Dict[str, Any]],
        schema_migrations: Optional[List[Dict[str, Any]]] = None,
        pass_threshold: Optional[float] = None,
    ) -> ProgressiveRolloutReport:
        threshold = self.pass_threshold if pass_threshold is None else pass_threshold
        migrations = list(schema_migrations or [])
        transitions: List[RolloutStageTransition] = []
        details: List[str] = []

        # 1. Preflight N-1 artifact digest + Expand-and-Contract compatibility gate
        preflight: RollbackGateReport = evaluate_rollback_gate(
            {
                "service": service,
                "current_release_n": current_release,
                "target_release_n_plus_1": target_release,
                "release_ledger": release_ledger,
                "schema_migrations": migrations,
            }
        )
        if not preflight.passed:
            details.append(f"Preflight N-1 rollback gate blocked rollout: {preflight.decision}")
            details.extend(preflight.details)
            transitions.append(
                RolloutStageTransition(
                    stage="0%",
                    next_stage="ABORTED",
                    traffic_pct=0,
                    canary_passed=False,
                    canary_score=0.0,
                    decision="ABORTED",
                    details=list(preflight.details),
                )
            )
            return ProgressiveRolloutReport(
                service=service,
                current_release=current_release,
                target_release=target_release,
                final_stage="0%",
                final_traffic_pct=0,
                status="ABORTED",
                rollback_triggered=False,
                rollback_report=asdict(preflight),
                transitions=transitions,
                passed=False,
                exit_code=1,
                details=details,
            )

        # 2. Progressive traffic shift: 1% -> 5% -> 25% -> 100%
        for stage in PROGRESSIVE_STAGES:
            metrics = stage_metrics(stage) if callable(stage_metrics) else stage_metrics.get(stage)
            if not metrics:
                rb = evaluate_rollback_gate(
                    {
                        "service": service,
                        "current_release_n": current_release,
                        "target_release_n_plus_1": target_release,
                        "release_ledger": release_ledger,
                        "schema_migrations": [],
                    }
                )
                msg = f"Missing canary metrics at stage {stage}; triggering safe rollback to {current_release}"
                details.append(msg)
                transitions.append(
                    RolloutStageTransition(
                        stage=stage,
                        next_stage="0%",
                        traffic_pct=0,
                        canary_passed=False,
                        canary_score=0.0,
                        decision="ROLLED_BACK",
                        details=[msg],
                    )
                )
                return ProgressiveRolloutReport(
                    service=service,
                    current_release=current_release,
                    target_release=target_release,
                    final_stage="0%",
                    final_traffic_pct=0,
                    status="ROLLED_BACK",
                    rollback_triggered=True,
                    rollback_report=asdict(rb),
                    transitions=transitions,
                    passed=False,
                    exit_code=1,
                    details=details,
                )

            verdict: CanaryVerdictReport = evaluate_canary(
                service=service,
                metrics_spec=metrics,
                current_stage=stage,
                pass_threshold=threshold,
            )

            if not verdict.passed:
                # Trigger rollback controller to revert cleanly to verified N-1 release
                rb_report: RollbackGateReport = evaluate_rollback_gate(
                    {
                        "service": service,
                        "current_release_n": current_release,
                        "target_release_n_plus_1": target_release,
                        "release_ledger": release_ledger,
                        "schema_migrations": [],
                    }
                )
                msg = (
                    f"Canary failure at stage {stage} (score={verdict.composite_score:.1f}%, "
                    f"critical={verdict.critical_failures}); rolled back to {current_release}"
                )
                details.append(msg)
                details.extend(verdict.details)
                transitions.append(
                    RolloutStageTransition(
                        stage=stage,
                        next_stage="0%",
                        traffic_pct=0,
                        canary_passed=False,
                        canary_score=verdict.composite_score,
                        decision="ROLLED_BACK",
                        critical_failures=list(verdict.critical_failures),
                        details=list(verdict.details),
                    )
                )
                return ProgressiveRolloutReport(
                    service=service,
                    current_release=current_release,
                    target_release=target_release,
                    final_stage="0%",
                    final_traffic_pct=0,
                    status="ROLLED_BACK",
                    rollback_triggered=True,
                    rollback_report=asdict(rb_report),
                    transitions=transitions,
                    passed=False,
                    exit_code=1,
                    details=details,
                )

            next_stage = NEXT_PROGRESSIVE_STAGE[stage]
            decision = "COMPLETED" if next_stage == "COMPLETED" else "PROMOTED"
            traffic_pct = STAGE_TRAFFIC_PCT[stage]
            details.append(
                f"Stage {stage} healthy (score={verdict.composite_score:.1f}%); transitioning -> {next_stage}"
            )
            transitions.append(
                RolloutStageTransition(
                    stage=stage,
                    next_stage=next_stage,
                    traffic_pct=traffic_pct,
                    canary_passed=True,
                    canary_score=verdict.composite_score,
                    decision=decision,
                    critical_failures=[],
                    details=list(verdict.details),
                )
            )

        return ProgressiveRolloutReport(
            service=service,
            current_release=current_release,
            target_release=target_release,
            final_stage="100%",
            final_traffic_pct=100,
            status="COMPLETED",
            rollback_triggered=False,
            rollback_report=asdict(preflight),
            transitions=transitions,
            passed=True,
            exit_code=0,
            details=details,
        )


def run_progressive_rollout(spec_dict: Dict[str, Any]) -> ProgressiveRolloutReport:
    """Convenience entrypoint taking a structured JSON rollout specification."""
    service = str(spec_dict["service"])
    current_release = str(spec_dict["current_release"])
    target_release = str(spec_dict["target_release"])
    stage_metrics = spec_dict["stage_metrics"]
    release_ledger = list(spec_dict["release_ledger"])
    schema_migrations = list(spec_dict.get("schema_migrations", []))
    pass_threshold = float(spec_dict.get("pass_threshold", 90.0))

    controller = ProgressiveRolloutController(pass_threshold=pass_threshold)
    return controller.run(
        service=service,
        current_release=current_release,
        target_release=target_release,
        stage_metrics=stage_metrics,
        release_ledger=release_ledger,
        schema_migrations=schema_migrations,
        pass_threshold=pass_threshold,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Progressive Rollout Controller (1% -> 5% -> 25% -> 100%)"
    )
    parser.add_argument("--spec", required=True, help="Path to rollout spec JSON file or inline JSON")
    parser.add_argument("--json", action="store_true", help="Emit JSON verdict")
    if argv is None:
        argv = sys.argv[1:]
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    try:
        raw_arg = args.spec.strip()
        raw_text = raw_arg if raw_arg.startswith("{") else Path(raw_arg).read_text(encoding="utf-8")
        payload = json.loads(raw_text)
        report = run_progressive_rollout(payload)
    except Exception as exc:
        sys.stderr.write(f"[ROLLOUT] Invalid spec: {exc}\n")
        return 2

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        badge = "🟢 ROLLOUT COMPLETED" if report.passed else f"❌ ROLLOUT {report.status}"
        print(f"[ROLLOUT] {badge} · {report.service} · {report.final_traffic_pct}% · Exit Code: {report.exit_code}")
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
