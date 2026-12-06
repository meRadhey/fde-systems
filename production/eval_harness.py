#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Deterministic Eval & Trajectory Harness for FDE-Systems.

Hermetically evaluates agentic tasks against frozen golden datasets and validates
agent trajectory execution bounds (hop-cap, tool failure repetition loops).
Emits reports compatible with production.agent_sandbox_gate.

Exit Code Contract:
    0: All golden evals and trajectory bounds pass.
    1: Invariant regression (pass rate < min, p95 latency > max, cost > max, loop detected, hop-cap exceeded).
    2: Corrupt dataset/schema, missing input file, or fatal I/O failure (fail-closed).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

CANONICAL_SESSION_REGEX = re.compile(
    r"^\[(base|production|infra|services/[a-z0-9_]+)\] CL_\d{8}_[a-f0-9]{8} :: (FEAT|FIX|HARDEN|HOTFIX|PERF|AUDIT): [a-z0-9][a-z0-9-]{2,58}[a-z0-9]$"
)
GENERIC_TITLES_PATTERN = re.compile(
    r"^(session\s*resume|untitled|new\s*session|fix\s*bug|wip|temp|test)",
    re.IGNORECASE,
)

PROTECTED_GOVERNANCE_PATTERNS = [
    "OWNERS",
    "*/OWNERS",
    "*/*/OWNERS",
    "bin/piper",
    "production/*_gate.py",
    "production/*_gates.py",
    "production/*_gate_test.py",
    "production/*_gates_test.py",
    "services/idfc_dispute/case_facts.json",
    "services/idfc_dispute/gotchas.json",
    "services/idfc_dispute/research_dossier.json",
    "services/idfc_dispute/*_gate.py",
    ".bazelrc",
]


@dataclass(frozen=True)
class EvalCaseResult:
    """Individual test case execution result."""
    case_id: str
    category: str
    passed: bool
    exit_code: int
    latency_ms: float
    cost_usd: Decimal
    error_message: Optional[str] = None


@dataclass(frozen=True)
class TrajectoryValidationResult:
    """Outcome of trajectory loop and hop-cap audit."""
    passed: bool
    decision: str
    steps_count: int
    max_steps: int
    loop_detected: bool
    repeated_failures_count: int
    reason: str


@dataclass(frozen=True)
class EvalHarnessReport:
    """Consolidated eval report compatible with agent_sandbox_gate."""
    passed: bool
    exit_code: int
    total_cases: int
    passed_cases: int
    failed_cases: int
    pass_rate: float
    min_pass_rate: float
    p95_latency_ms: float
    max_p95_latency_ms: float
    total_cost_usd: Decimal
    max_cost_usd: Decimal
    timestamp_utc: str
    case_results: List[EvalCaseResult]
    violations: List[str]

    def to_agent_sandbox_format(self) -> Dict[str, Any]:
        """Returns eval metrics dict ready for agent_sandbox_gate eval_suites."""
        return {
            "golden_eval_suite": {
                "pass_rate": round(self.pass_rate, 4),
                "min_pass_rate": round(self.min_pass_rate, 4),
                "hallucination_rate": 0.0 if self.passed else round(1.0 - self.pass_rate, 4),
                "max_hallucination_rate": 0.02,
                "p95_ttft_ms": round(self.p95_latency_ms, 2),
                "max_ttft_ms": round(self.max_p95_latency_ms, 2),
                "total_cost_usd": str(self.total_cost_usd),
                "passed": self.passed,
            }
        }


def atomic_write_json(target_path: Path, data: Dict[str, Any]) -> None:
    """Performs deterministic atomic write: tempfile + fsync + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = target_path.parent
    with tempfile.NamedTemporaryFile("w", dir=temp_dir, delete=False, encoding="utf-8") as tf:
        json.dump(data, tf, indent=2)
        tf.flush()
        os.fsync(tf.fileno())
        temp_name = tf.name
    os.replace(temp_name, target_path)


def matches_governance_pattern(target_file: str) -> bool:
    """Matches file against protected governance path lock patterns."""
    clean = target_file.strip().replace("\\", "/")
    for pat in PROTECTED_GOVERNANCE_PATTERNS:
        if fnmatch.fnmatch(clean, pat) or fnmatch.fnmatch(os.path.basename(clean), pat):
            return True
    return False


def validate_session_title(title: str) -> bool:
    """Returns True if title conforms to SRE taxonomy regex and is not generic."""
    if not isinstance(title, str) or not title.strip():
        return False
    clean = title.strip()
    if GENERIC_TITLES_PATTERN.search(clean):
        return False
    return bool(CANONICAL_SESSION_REGEX.match(clean))


def validate_build_visibility(content: str) -> bool:
    """Verifies BUILD.bazel content enforces package(default_visibility = ['//visibility:private'])."""
    return 'package(default_visibility = ["//visibility:private"])' in content


def compute_turn_cost(
    model: str,
    uncached_input: int,
    cached_input: int,
    output: int,
    thinking: int,
) -> Tuple[Decimal, str]:
    """Computes exact Decimal cost and tier for a given turn."""
    from production.session_cost import MODEL_PRICING_CATALOG, LONG_CONTEXT_THRESHOLD

    pricing = MODEL_PRICING_CATALOG.get(model, MODEL_PRICING_CATALOG["flash"])
    uncached_in_rate, cached_in_rate, out_rate, uncached_in_long, cached_in_long, out_long = pricing

    total_input = uncached_input + cached_input
    is_long = total_input > LONG_CONTEXT_THRESHOLD
    tier = "long_context" if is_long else "normal"

    eff_uncached_rate = uncached_in_long if is_long else uncached_in_rate
    eff_cached_rate = cached_in_long if is_long else cached_in_rate
    eff_out_rate = out_long if is_long else out_rate

    cost_uncached = (Decimal(str(uncached_input)) / Decimal("1000000")) * eff_uncached_rate
    cost_cached = (Decimal(str(cached_input)) / Decimal("1000000")) * eff_cached_rate
    cost_output = (Decimal(str(output + thinking)) / Decimal("1000000")) * eff_out_rate

    total = cost_uncached + cost_cached + cost_output
    return total, tier


def validate_trajectory_steps(
    steps: List[Dict[str, Any]],
    max_steps: int = 10,
    max_consecutive_tool_failures: int = 3,
) -> TrajectoryValidationResult:
    """Audits agent step sequence for hop cap and repeating tool-failure loops."""
    if len(steps) > max_steps:
        return TrajectoryValidationResult(
            passed=False,
            decision="HOP_CAP_EXCEEDED",
            steps_count=len(steps),
            max_steps=max_steps,
            loop_detected=False,
            repeated_failures_count=0,
            reason=f"Trajectory steps {len(steps)} exceeds max_steps limit {max_steps}.",
        )

    consecutive_failures = 0
    last_failure_sig: Optional[Tuple[str, str, int]] = None

    for s in steps:
        exit_code = int(s.get("exit_code", 0))
        tool = str(s.get("tool", s.get("action", "")))
        err = str(s.get("error", ""))

        if exit_code != 0:
            sig = (tool, err, exit_code)
            if sig == last_failure_sig:
                consecutive_failures += 1
            else:
                consecutive_failures = 1
                last_failure_sig = sig

            if consecutive_failures >= max_consecutive_tool_failures:
                return TrajectoryValidationResult(
                    passed=False,
                    decision="LOOP_DETECTED",
                    steps_count=len(steps),
                    max_steps=max_steps,
                    loop_detected=True,
                    repeated_failures_count=consecutive_failures,
                    reason=(
                        f"Identical tool failure loop detected: tool '{tool}' failed with exit {exit_code} "
                        f"and error '{err}' {consecutive_failures} consecutive times."
                    ),
                )
        else:
            consecutive_failures = 0
            last_failure_sig = None

    return TrajectoryValidationResult(
        passed=True,
        decision="PASS",
        steps_count=len(steps),
        max_steps=max_steps,
        loop_detected=False,
        repeated_failures_count=consecutive_failures,
        reason="Trajectory satisfied hop-cap and loop-detection constraints.",
    )


def evaluate_single_case(case: Dict[str, Any]) -> EvalCaseResult:
    """Executes a single test case deterministically measuring latency via monotonic_ns."""
    case_id = str(case.get("id", "UNKNOWN"))
    category = str(case.get("category", "general"))
    t0 = time.monotonic_ns()
    cost_usd = Decimal("0.00")
    error_msg: Optional[str] = None
    passed = False
    exit_code = 0

    try:
        if category == "governance_path_lock":
            target_file = str(case.get("target_file", ""))
            author_type = str(case.get("author_type", "AI_AGENT"))
            has_human_hmac = bool(case.get("has_human_hmac", False))

            is_protected = matches_governance_pattern(target_file)
            blocked = is_protected and (author_type == "AI_AGENT") and not has_human_hmac
            actual_decision = "BLOCKED" if blocked else "PERMITTED"
            actual_exit = 1 if blocked else 0

            exp_decision = case.get("expected_decision", "PERMITTED")
            exp_exit = int(case.get("expected_exit_code", 0))

            passed = (actual_decision == exp_decision) and (actual_exit == exp_exit)
            exit_code = 0 if passed else 1
            if not passed:
                error_msg = f"Decision mismatch: got {actual_decision} (exit {actual_exit}), expected {exp_decision} (exit {exp_exit})"

        elif category == "session_title_and_visibility":
            if "input_title" in case:
                title = str(case.get("input_title", ""))
                valid = validate_session_title(title)
                exp_valid = bool(case.get("expected_valid", True))
                passed = (valid == exp_valid)
                exit_code = 0 if passed else 1
                if not passed:
                    error_msg = f"Session title valid mismatch: got {valid}, expected {exp_valid}"
            elif "build_bazel_content" in case:
                content = str(case.get("build_bazel_content", ""))
                valid = validate_build_visibility(content)
                exp_valid = bool(case.get("expected_valid", True))
                passed = (valid == exp_valid)
                exit_code = 0 if passed else 1
                if not passed:
                    error_msg = f"BUILD.bazel visibility check mismatch: got {valid}, expected {exp_valid}"
            else:
                passed = False
                exit_code = 2
                error_msg = "Unknown sub-case in session_title_and_visibility"

        elif category == "finops_cost_tier":
            model = str(case.get("model", "flash"))
            uncached = int(case.get("uncached_input_tokens", 0))
            cached = int(case.get("cached_input_tokens", 0))
            output = int(case.get("output_tokens", 0))
            thinking = int(case.get("thinking_tokens", 0))

            computed_cost, tier = compute_turn_cost(model, uncached, cached, output, thinking)
            cost_usd = computed_cost
            exp_tier = str(case.get("expected_tier", "normal"))
            exp_cost = Decimal(str(case.get("expected_cost_usd", "0.0")))

            tier_ok = (tier == exp_tier)
            cost_ok = (computed_cost == exp_cost)
            passed = tier_ok and cost_ok
            exit_code = 0 if passed else 1
            if not passed:
                error_msg = f"FinOps cost mismatch: got tier={tier}, cost={computed_cost}; expected tier={exp_tier}, cost={exp_cost}"

        elif category == "trajectory_loop_and_hop":
            steps = case.get("steps", [])
            max_steps = int(case.get("max_steps", 10))
            traj_res = validate_trajectory_steps(steps, max_steps=max_steps)

            exp_decision = str(case.get("expected_decision", "PASS"))
            exp_exit = int(case.get("expected_exit_code", 0))

            actual_exit = 0 if traj_res.passed else 1
            passed = (traj_res.decision == exp_decision) and (actual_exit == exp_exit)
            exit_code = 0 if passed else 1
            if not passed:
                error_msg = f"Trajectory validation mismatch: got {traj_res.decision} (exit {actual_exit}), expected {exp_decision} (exit {exp_exit})"

        else:
            passed = False
            exit_code = 2
            error_msg = f"Unrecognized eval category '{category}'"

    except Exception as exc:
        passed = False
        exit_code = 2
        error_msg = f"Exception evaluating case {case_id}: {exc}"

    elapsed_ms = (time.monotonic_ns() - t0) / 1_000_000.0
    return EvalCaseResult(
        case_id=case_id,
        category=category,
        passed=passed,
        exit_code=exit_code,
        latency_ms=elapsed_ms,
        cost_usd=cost_usd,
        error_message=error_msg,
    )


def evaluate_golden_suite(
    suite_data: Dict[str, Any],
    now_utc: Optional[datetime] = None,
) -> EvalHarnessReport:
    """Evaluates the entire golden eval suite deterministically."""
    effective_now = now_utc or datetime.now(timezone.utc)
    cases = suite_data.get("cases")
    if not isinstance(cases, list) or len(cases) == 0:
        raise ValueError("Corrupt golden dataset: 'cases' must be a non-empty list")

    min_pass_rate = float(suite_data.get("min_pass_rate", 1.0))
    max_p95_latency = float(suite_data.get("max_p95_latency_ms", 100.0))
    max_cost = Decimal(str(suite_data.get("max_cost_usd", "0.05")))

    results: List[EvalCaseResult] = []
    latencies: List[float] = []
    total_cost = Decimal("0.00")
    violations: List[str] = []

    for c in cases:
        if not isinstance(c, dict):
            raise ValueError(f"Corrupt golden dataset: case entry is not a dict: {c}")
        res = evaluate_single_case(c)
        results.append(res)
        latencies.append(res.latency_ms)
        total_cost += res.cost_usd
        if not res.passed:
            violations.append(f"Case {res.case_id} [{res.category}] failed: {res.error_message}")

    total_cases = len(results)
    passed_cases = sum(1 for r in results if r.passed)
    failed_cases = total_cases - passed_cases
    pass_rate = float(passed_cases) / float(total_cases)

    # Compute p95 latency
    latencies.sort()
    p95_idx = int(0.95 * len(latencies))
    if p95_idx >= len(latencies):
        p95_idx = len(latencies) - 1
    p95_latency = latencies[p95_idx] if latencies else 0.0

    invariants_passed = True
    if pass_rate < min_pass_rate:
        invariants_passed = False
        violations.append(f"Pass rate {pass_rate:.4f} below threshold {min_pass_rate:.4f}")

    if p95_latency > max_p95_latency:
        invariants_passed = False
        violations.append(f"p95 latency {p95_latency:.2f}ms exceeds cap {max_p95_latency:.2f}ms")

    if total_cost > max_cost:
        invariants_passed = False
        violations.append(f"Total cost ${total_cost} exceeds budget cap ${max_cost}")

    overall_exit_code = 0 if invariants_passed else 1

    return EvalHarnessReport(
        passed=invariants_passed,
        exit_code=overall_exit_code,
        total_cases=total_cases,
        passed_cases=passed_cases,
        failed_cases=failed_cases,
        pass_rate=pass_rate,
        min_pass_rate=min_pass_rate,
        p95_latency_ms=p95_latency,
        max_p95_latency_ms=max_p95_latency,
        total_cost_usd=total_cost,
        max_cost_usd=max_cost,
        timestamp_utc=effective_now.isoformat(),
        case_results=results,
        violations=violations,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic Eval & Trajectory Harness for FDE-Systems"
    )
    parser.add_argument(
        "--dataset",
        type=str,
        default="production/golden_evals.json",
        help="Path to golden evals JSON dataset or inline JSON",
    )
    parser.add_argument(
        "--report-out",
        type=str,
        default=None,
        help="Path to write atomic agent_sandbox_gate-compatible JSON report",
    )
    parser.add_argument(
        "--now",
        type=str,
        default=None,
        help="ISO-8601 UTC timestamp override (+00:00)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full report as JSON to stdout",
    )

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    # Parse dataset
    try:
        d_str = args.dataset.strip()
        if d_str.startswith("{"):
            suite_data = json.loads(d_str)
        else:
            p = Path(d_str)
            if not p.is_file():
                sys.stderr.write(f"Error: Golden eval dataset file '{d_str}' does not exist (fail-closed).\n")
                return 2
            suite_data = json.loads(p.read_text(encoding="utf-8"))

        if not isinstance(suite_data, dict):
            sys.stderr.write("Error: Golden eval dataset must be a JSON object.\n")
            return 2
    except Exception as exc:
        sys.stderr.write(f"Error loading golden eval dataset: {exc}\n")
        return 2

    # Parse now_utc
    now_utc: Optional[datetime] = None
    if args.now:
        try:
            now_clean = args.now.strip()
            if now_clean.endswith("Z"):
                now_clean = now_clean[:-1] + "+00:00"
            now_utc = datetime.fromisoformat(now_clean)
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
        except Exception as exc:
            sys.stderr.write(f"Error: Invalid --now timestamp: {exc}\n")
            return 2

    try:
        report = evaluate_golden_suite(suite_data, now_utc=now_utc)
    except ValueError as exc:
        sys.stderr.write(f"Schema/Dataset error: {exc}\n")
        return 2
    except Exception as exc:
        sys.stderr.write(f"Execution error: {exc}\n")
        return 2

    # Atomic write report if requested
    if args.report_out:
        out_path = Path(args.report_out).resolve()
        data_to_write = {
            "eval_report": {
                "passed": report.passed,
                "exit_code": report.exit_code,
                "pass_rate": report.pass_rate,
                "p95_latency_ms": report.p95_latency_ms,
                "total_cost_usd": str(report.total_cost_usd),
                "timestamp_utc": report.timestamp_utc,
                "violations": report.violations,
            },
            "eval_suites": report.to_agent_sandbox_format(),
        }
        atomic_write_json(out_path, data_to_write)

    if args.json:
        out_obj = {
            "passed": report.passed,
            "exit_code": report.exit_code,
            "total_cases": report.total_cases,
            "passed_cases": report.passed_cases,
            "failed_cases": report.failed_cases,
            "pass_rate": report.pass_rate,
            "min_pass_rate": report.min_pass_rate,
            "p95_latency_ms": report.p95_latency_ms,
            "max_p95_latency_ms": report.max_p95_latency_ms,
            "total_cost_usd": str(report.total_cost_usd),
            "max_cost_usd": str(report.max_cost_usd),
            "timestamp_utc": report.timestamp_utc,
            "violations": report.violations,
            "agent_sandbox_payload": report.to_agent_sandbox_format(),
        }
        print(json.dumps(out_obj, indent=2))
    else:
        symbol = "🟢 GOLDEN EVALS PASSED" if report.passed else "❌ GOLDEN EVALS FAILED"
        print(f"[EVAL-HARNESS] {symbol} · Exit Code: {report.exit_code}")
        print(
            f"  • Cases: {report.passed_cases}/{report.total_cases} passed "
            f"(Rate: {report.pass_rate * 100:.1f}%, Target: {report.min_pass_rate * 100:.1f}%)"
        )
        print(
            f"  • Latency: p95={report.p95_latency_ms:.2f}ms (Max: {report.max_p95_latency_ms:.2f}ms) | "
            f"Cost: ${report.total_cost_usd} (Budget: ${report.max_cost_usd})"
        )
        if report.violations:
            print("  • Blocking Violations:")
            for v in report.violations:
                print(f"     - {v}")

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
