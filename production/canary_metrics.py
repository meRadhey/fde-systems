#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Automated Kayenta Metric Canary & Progressive Rollout Gate.

Applies two-sided Mann-Whitney U statistical testing with tie correction and
normal approximation z-scores to evaluate canary health across progressive
rollout stages (1% -> 5% -> 25% -> 50% -> 100%).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
import statistics
import sys
from typing import Any, Dict, List, Optional, Tuple

MIN_SAMPLE_SIZE = 20
DEFAULT_ALPHA = 0.01
DEFAULT_PASS_THRESHOLD = 90.0

ROLLOUT_STAGES = ["1%", "5%", "25%", "50%", "100%"]
NEXT_STAGE_MAP = {
    "1%": "5%",
    "5%": "25%",
    "25%": "50%",
    "50%": "100%",
    "100%": "COMPLETED",
}


@dataclass(frozen=True)
class MetricEvaluation:
    """Evaluation result for an individual metric."""

    metric_name: str
    direction: str  # "LOWER_IS_BETTER" or "HIGHER_IS_BETTER"
    critical: bool
    weight: float
    max_regression_pct: float
    alpha: float
    baseline_count: int
    canary_count: int
    baseline_median: float
    canary_median: float
    relative_shift_pct: float
    u_statistic: float
    z_score: float
    p_value: float
    statistically_significant: bool
    regression_detected: bool
    passed: bool
    reason: str


@dataclass(frozen=True)
class CanaryVerdictReport:
    """Consolidated Kayenta canary analysis report across all metrics."""

    service: str
    current_stage: str
    next_stage: Optional[str]
    composite_score: float
    pass_threshold: float
    critical_failures: List[str]
    decision: str  # "ADVANCE_ROLLOUT_STAGE" or "ROLLBACK_CANARY"
    passed: bool
    exit_code: int
    metric_evaluations: Dict[str, Dict[str, Any]]
    details: List[str] = field(default_factory=list)


def mann_whitney_u_test(
    baseline: List[float], canary: List[float]
) -> Tuple[float, float, float]:
    """Computes two-sided Mann-Whitney U test with tie correction and normal z-score.

    Returns:
        (u_statistic, z_score, p_value)
    """
    n1 = len(baseline)
    n2 = len(canary)
    if n1 < MIN_SAMPLE_SIZE or n2 < MIN_SAMPLE_SIZE:
        raise ValueError(
            f"Insufficient sample size: baseline={n1}, canary={n2}. Minimum required is {MIN_SAMPLE_SIZE} per sample."
        )

    # Combine observations and track source (1 for baseline, 2 for canary)
    combined: List[Tuple[float, int]] = sorted(
        [(val, 1) for val in baseline] + [(val, 2) for val in canary],
        key=lambda pair: pair[0],
    )
    N = n1 + n2

    # Compute fractional ranks with tie correction
    ranks: List[float] = [0.0] * N
    idx = 0
    tied_groups: List[int] = []

    while idx < N:
        j = idx
        while j < N and combined[j][0] == combined[idx][0]:
            j += 1
        tie_count = j - idx
        if tie_count > 1:
            tied_groups.append(tie_count)
        avg_rank = (idx + 1 + j) / 2.0
        for k in range(idx, j):
            ranks[k] = avg_rank
        idx = j

    # Sum of ranks for baseline
    r1 = sum(ranks[i] for i in range(N) if combined[i][1] == 1)

    # U statistics
    u1 = r1 - (n1 * (n1 + 1)) / 2.0
    u2 = (n1 * n2) - u1
    u = min(u1, u2)

    # Mean and variance with tie correction
    mu_u = (n1 * n2) / 2.0
    tie_term = (
        sum(t**3 - t for t in tied_groups) / float(N * (N - 1))
        if N > 1 and tied_groups
        else 0.0
    )
    var_u = (n1 * n2 / 12.0) * ((N + 1) - tie_term)
    std_u = math.sqrt(var_u) if var_u > 0.0 else 0.0

    # Continuity correction
    diff = abs(u - mu_u)
    if diff <= 0.5 or std_u == 0.0:
        z = 0.0
    else:
        z = (diff - 0.5) / std_u

    # Two-sided p-value using erfc
    p = math.erfc(z / math.sqrt(2.0))
    # Constrain to [0.0, 1.0]
    p_clamped = max(0.0, min(1.0, p))

    return u, round(z, 4), round(p_clamped, 6)


def evaluate_metric(
    name: str,
    spec: Dict[str, Any],
) -> MetricEvaluation:
    """Evaluates a single metric against baseline and canary sample distributions."""
    baseline = spec.get("baseline_samples", [])
    canary = spec.get("canary_samples", [])

    if not isinstance(baseline, list) or not isinstance(canary, list):
        raise ValueError(f"Metric '{name}' samples must be lists of floats")

    direction = spec.get("direction", "LOWER_IS_BETTER").upper()
    if direction not in ("LOWER_IS_BETTER", "HIGHER_IS_BETTER"):
        raise ValueError(f"Metric '{name}' invalid direction: {direction}")

    critical = bool(spec.get("critical", False))
    weight = float(spec.get("weight", 1.0))
    if weight <= 0.0:
        raise ValueError(f"Metric '{name}' weight must be positive: {weight}")

    max_regression_pct = float(spec.get("max_regression_pct", 5.0))
    alpha = float(spec.get("alpha", DEFAULT_ALPHA))

    # Convert to floats
    b_vals = [float(x) for x in baseline]
    c_vals = [float(x) for x in canary]

    u_stat, z_score, p_val = mann_whitney_u_test(b_vals, c_vals)

    med_b = statistics.median(b_vals)
    med_c = statistics.median(c_vals)

    # Compute relative median shift %
    if med_b != 0.0:
        rel_shift_pct = ((med_c - med_b) / abs(med_b)) * 100.0
    else:
        rel_shift_pct = (med_c - med_b) * 100.0

    stat_sig = p_val < alpha

    # Regression detection based on direction
    regression_detected = False
    if direction == "LOWER_IS_BETTER":
        # Degradation if canary median is higher than baseline by > max_regression_pct
        if rel_shift_pct > max_regression_pct:
            regression_detected = True
    else:  # HIGHER_IS_BETTER
        # Degradation if canary median is lower than baseline by > max_regression_pct
        if rel_shift_pct < -max_regression_pct:
            regression_detected = True

    # Metric fails if regression is statistically significant
    metric_failed = stat_sig and regression_detected
    passed = not metric_failed

    reason = "Healthy"
    if metric_failed:
        reason = (
            f"Statistically significant regression (p={p_val:.6f} < {alpha}, "
            f"shift={rel_shift_pct:+.2f}% vs threshold {max_regression_pct:.1f}%)"
        )
    elif regression_detected and not stat_sig:
        reason = f"Shift observed ({rel_shift_pct:+.2f}%) but not statistically significant (p={p_val:.6f} >= {alpha})"

    return MetricEvaluation(
        metric_name=name,
        direction=direction,
        critical=critical,
        weight=weight,
        max_regression_pct=max_regression_pct,
        alpha=alpha,
        baseline_count=len(b_vals),
        canary_count=len(c_vals),
        baseline_median=round(med_b, 4),
        canary_median=round(med_c, 4),
        relative_shift_pct=round(rel_shift_pct, 2),
        u_statistic=round(u_stat, 2),
        z_score=z_score,
        p_value=p_val,
        statistically_significant=stat_sig,
        regression_detected=regression_detected,
        passed=passed,
        reason=reason,
    )


def evaluate_canary(
    service: str,
    metrics_spec: Dict[str, Dict[str, Any]],
    current_stage: str = "1%",
    pass_threshold: float = DEFAULT_PASS_THRESHOLD,
) -> CanaryVerdictReport:
    """Evaluates all metrics in the canary analysis suite."""
    if not metrics_spec:
        raise ValueError("metrics_spec cannot be empty")
    if current_stage not in ROLLOUT_STAGES:
        raise ValueError(
            f"Invalid current_stage '{current_stage}'; must be one of {ROLLOUT_STAGES}"
        )
    if pass_threshold <= 0.0 or pass_threshold > 100.0:
        raise ValueError(f"pass_threshold must be in (0, 100]: {pass_threshold}")

    evaluations: Dict[str, Dict[str, Any]] = {}
    critical_failures: List[str] = []
    details: List[str] = []

    total_weight = 0.0
    passed_weight = 0.0

    for name, spec in metrics_spec.items():
        res = evaluate_metric(name, spec)
        total_weight += res.weight
        if res.passed:
            passed_weight += res.weight
        else:
            if res.critical:
                critical_failures.append(name)
            details.append(
                f"Metric '{name}' FAILED: {res.reason} (Shift: {res.relative_shift_pct:+.2f}%, p={res.p_value:.6f})"
            )

        evaluations[name] = asdict(res)

    composite_score = (
        (passed_weight / total_weight) * 100.0 if total_weight > 0.0 else 0.0
    )

    canary_passed = (
        len(critical_failures) == 0 and composite_score >= pass_threshold
    )

    if canary_passed:
        decision = "ADVANCE_ROLLOUT_STAGE"
        next_stage = NEXT_STAGE_MAP[current_stage]
        exit_code = 0
        details.append(
            f"All critical metrics passed. Composite score {composite_score:.1f}% >= threshold {pass_threshold:.1f}%. "
            f"Advancing from {current_stage} -> {next_stage}."
        )
    else:
        decision = "ROLLBACK_CANARY"
        next_stage = None
        exit_code = 1
        if critical_failures:
            details.append(
                f"Critical metric failure detected on: {', '.join(critical_failures)}. Immediate rollback mandated."
            )
        if composite_score < pass_threshold:
            details.append(
                f"Composite score {composite_score:.1f}% below pass threshold {pass_threshold:.1f}%."
            )

    return CanaryVerdictReport(
        service=service,
        current_stage=current_stage,
        next_stage=next_stage,
        composite_score=round(composite_score, 2),
        pass_threshold=pass_threshold,
        critical_failures=critical_failures,
        decision=decision,
        passed=canary_passed,
        exit_code=exit_code,
        metric_evaluations=evaluations,
        details=details,
    )


def load_canary_input_json(raw: str) -> Dict[str, Any]:
    """Loads and validates canary input payload."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Corrupt JSON input: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Input payload must be a JSON object, got {type(data).__name__}")

    if "service" not in data or not data["service"]:
        raise ValueError("Missing required 'service' field")
    if "metrics" not in data or not isinstance(data["metrics"], dict):
        raise ValueError("Missing or invalid 'metrics' mapping")

    return data


def main(argv: Optional[List[str]] = None) -> int:
    """CLI contract runner for Automated Kayenta Metric Canary Gate:

    Exit 0: Canary healthy -> advance rollout stage.
    Exit 1: Statistically significant degradation or critical metric failure -> immediate rollback.
    Exit 2: Insufficient sample size (n < 20) or malformed input / schema error.
    """
    parser = argparse.ArgumentParser(
        description="Automated Kayenta Metric Canary & Progressive Rollout Gate."
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Path to canary input JSON file or inline JSON string",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output structured JSON verdict",
    )

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    # Load input
    try:
        in_str = args.input.strip()
        if in_str.startswith("{"):
            raw_input = in_str
        else:
            raw_input = Path(args.input).read_text(encoding="utf-8")
        payload = load_canary_input_json(raw_input)
    except Exception as exc:
        sys.stderr.write(f"Error loading --input: {exc}\n")
        return 2

    try:
        service = payload["service"]
        current_stage = payload.get("current_stage", "1%")
        pass_threshold = float(payload.get("pass_threshold", DEFAULT_PASS_THRESHOLD))
        metrics_spec = payload["metrics"]

        report = evaluate_canary(
            service=service,
            metrics_spec=metrics_spec,
            current_stage=current_stage,
            pass_threshold=pass_threshold,
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    out_dict = {
        "service": report.service,
        "current_stage": report.current_stage,
        "next_stage": report.next_stage,
        "decision": report.decision,
        "composite_score": report.composite_score,
        "pass_threshold": report.pass_threshold,
        "critical_failures": report.critical_failures,
        "passed": report.passed,
        "exit_code": report.exit_code,
        "details": report.details,
        "metric_evaluations": report.metric_evaluations,
    }

    if args.json:
        print(json.dumps(out_dict, indent=2))
    else:
        symbol = "🟢 CANARY HEALTHY" if report.passed else "❌ CANARY DEGRADED (ROLLBACK)"
        print(f"[KAYENTA-CANARY] {symbol} · Exit Code: {report.exit_code}")
        print(
            f"  • Service: {report.service} | Stage: {report.current_stage} -> {report.next_stage or 'ROLLBACK'} | "
            f"Score: {report.composite_score:.1f}% (Threshold: {report.pass_threshold:.1f}%)"
        )
        print(f"  • Decision: {report.decision}")
        if report.critical_failures:
            print(f"  • Critical Failures: {', '.join(report.critical_failures)}")
        if report.details:
            print("  • Diagnostic Details:")
            for d in report.details:
                print(f"     - {d}")

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
