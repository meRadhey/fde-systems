#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google SRE Ch. 21/22 — Cascading Failure & Retry-Storm Circuit Breaker.

Implements canonical Google SRE reliability patterns:
1. 3-State Circuit Breaker (CLOSED, OPEN, HALF_OPEN) with sliding failure window
   and time-injected cooldown transitions.
2. Google Retry Budget Invariant:
   Total retries across a rolling window MUST NOT exceed max_retry_ratio (default 0.10 = 10%),
   preventing 3x-9x retry storms during partial outages and downstream brownouts.

CLI Contract:
  Exit 0: Circuit CLOSED and retry budget within cap.
  Exit 1: Circuit OPEN / HALF_OPEN degraded OR retry budget breached.
  Exit 2: Bad input / invalid JSON / schema error.
"""

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple


class CircuitState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


DEFAULT_FAILURE_THRESHOLD = 0.50  # 50% failures in window trips breaker
DEFAULT_WINDOW_SIZE = 20
DEFAULT_COOLDOWN_SECONDS = 30.0
DEFAULT_HALF_OPEN_TRIALS = 3
DEFAULT_MAX_RETRY_RATIO = 0.10  # 10% Google SRE retry budget
DEFAULT_MIN_REQUESTS = 5


def parse_utc_timestamp(ts_str: str) -> datetime:
    """Parses ISO-8601 UTC timestamp string."""
    clean = ts_str.strip()
    if clean.endswith("Z"):
        clean = clean[:-1] + "+00:00"
    dt = datetime.fromisoformat(clean)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass
class CircuitBreakerConfig:
    failure_rate_threshold: float = DEFAULT_FAILURE_THRESHOLD
    sliding_window_size: int = DEFAULT_WINDOW_SIZE
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS
    half_open_success_trials: int = DEFAULT_HALF_OPEN_TRIALS
    max_retry_ratio: float = DEFAULT_MAX_RETRY_RATIO
    min_requests_to_evaluate: int = DEFAULT_MIN_REQUESTS


@dataclass
class CircuitBreakerSnapshot:
    service: str
    state: CircuitState
    request_history: List[str] = field(default_factory=list)  # "SUCCESS" or "FAILURE"
    tripped_at_utc: Optional[str] = None
    trial_successes: int = 0
    trial_failures: int = 0
    original_requests_count: int = 0
    retry_attempts_count: int = 0


@dataclass
class CircuitBreakerEvaluation:
    service: str
    initial_state: CircuitState
    current_state: CircuitState
    passed: bool
    exit_code: int
    decision: str
    failure_rate: float
    total_in_window: int
    failures_in_window: int
    retry_ratio: float
    max_retry_ratio: float
    retry_budget_breached: bool
    details: List[str] = field(default_factory=list)


def evaluate_circuit_breaker(
    snapshot: CircuitBreakerSnapshot,
    now_utc: datetime,
    config: Optional[CircuitBreakerConfig] = None,
) -> CircuitBreakerEvaluation:
    """Evaluates 3-state circuit transitions and the Google SRE retry budget."""
    if config is None:
        config = CircuitBreakerConfig()

    details: List[str] = []
    initial_state = snapshot.state
    current_state = initial_state

    # 1. Enforce Google SRE Retry Budget Invariant: retry_ratio <= max_retry_ratio
    orig_reqs = max(0, snapshot.original_requests_count)
    retries = max(0, snapshot.retry_attempts_count)
    retry_ratio = retries / max(1, orig_reqs)
    retry_budget_breached = False

    if orig_reqs > 0 and retries > 0:
        if retry_ratio > config.max_retry_ratio:
            retry_budget_breached = True
            details.append(
                f"Retry budget breached: {retries} retries on {orig_reqs} original requests "
                f"(ratio {retry_ratio:.3f} > {config.max_retry_ratio:.3f}). Retry storm prevention active."
            )
        else:
            details.append(
                f"Retry budget compliant: ratio {retry_ratio:.3f} <= cap {config.max_retry_ratio:.3f}."
            )

    # 2. Evaluate State Transitions
    window = snapshot.request_history[-config.sliding_window_size:] if snapshot.request_history else []
    total_in_window = len(window)
    failures_in_window = sum(1 for r in window if r.upper() in ("FAILURE", "FAIL", "ERROR"))
    failure_rate = (failures_in_window / total_in_window) if total_in_window > 0 else 0.0

    if initial_state == CircuitState.CLOSED:
        if total_in_window >= config.min_requests_to_evaluate and failure_rate >= config.failure_rate_threshold:
            current_state = CircuitState.OPEN
            details.append(
                f"Circuit tripped CLOSED -> OPEN: Failure rate {failure_rate:.2%} in sliding window "
                f"exceeds threshold {config.failure_rate_threshold:.2%} ({failures_in_window}/{total_in_window} failed)."
            )
        else:
            details.append(
                f"Circuit healthy CLOSED: Failure rate {failure_rate:.2%} ({failures_in_window}/{total_in_window})."
            )

    elif initial_state == CircuitState.OPEN:
        if snapshot.tripped_at_utc:
            tripped_dt = parse_utc_timestamp(snapshot.tripped_at_utc)
            elapsed = (now_utc - tripped_dt).total_seconds()
            if elapsed >= config.cooldown_seconds:
                current_state = CircuitState.HALF_OPEN
                details.append(
                    f"Cooldown elapsed ({elapsed:.1f}s >= {config.cooldown_seconds:.1f}s). "
                    f"Circuit transitioning OPEN -> HALF_OPEN for trial probing."
                )
            else:
                details.append(
                    f"Circuit remains OPEN: In cooldown ({elapsed:.1f}s < {config.cooldown_seconds:.1f}s)."
                )
        else:
            details.append("Circuit remains OPEN: No tripped_at_utc timestamp provided.")

    elif initial_state == CircuitState.HALF_OPEN:
        if snapshot.trial_failures > 0:
            current_state = CircuitState.OPEN
            details.append(
                f"Trial probing failed ({snapshot.trial_failures} failure(s)). Circuit reverted HALF_OPEN -> OPEN."
            )
        elif snapshot.trial_successes >= config.half_open_success_trials:
            current_state = CircuitState.CLOSED
            details.append(
                f"Trial probing succeeded ({snapshot.trial_successes} consecutive successes). "
                f"Circuit recovered HALF_OPEN -> CLOSED."
            )
        else:
            details.append(
                f"Circuit remains HALF_OPEN: {snapshot.trial_successes}/{config.half_open_success_trials} trials completed."
            )

    # 3. Final Gate Verdict
    # Exit 0 if circuit is CLOSED AND retry budget within cap.
    # Exit 1 if circuit is OPEN/HALF_OPEN or retry budget is breached.
    is_healthy = (current_state == CircuitState.CLOSED) and not retry_budget_breached
    exit_code = 0 if is_healthy else 1

    if retry_budget_breached and current_state != CircuitState.CLOSED:
        decision = "CIRCUIT_OPEN_AND_RETRY_BUDGET_BREACHED"
    elif retry_budget_breached:
        decision = "RETRY_BUDGET_BREACHED"
    elif current_state == CircuitState.OPEN:
        decision = "CIRCUIT_OPEN"
    elif current_state == CircuitState.HALF_OPEN:
        decision = "CIRCUIT_HALF_OPEN"
    else:
        decision = "CIRCUIT_CLOSED_HEALTHY"

    return CircuitBreakerEvaluation(
        service=snapshot.service,
        initial_state=initial_state,
        current_state=current_state,
        passed=is_healthy,
        exit_code=exit_code,
        decision=decision,
        failure_rate=failure_rate,
        total_in_window=total_in_window,
        failures_in_window=failures_in_window,
        retry_ratio=retry_ratio,
        max_retry_ratio=config.max_retry_ratio,
        retry_budget_breached=retry_budget_breached,
        details=details,
    )


def load_state_json(raw_json: str) -> CircuitBreakerSnapshot:
    """Loads and validates circuit breaker state snapshot."""
    data = json.loads(raw_json)
    if not isinstance(data, dict):
        raise ValueError("Circuit breaker state must be a JSON object")

    service = data.get("service", "unknown_service")
    state_str = data.get("state", "CLOSED").upper()
    try:
        state = CircuitState(state_str)
    except ValueError:
        raise ValueError(f"Invalid circuit state: '{state_str}'. Valid: {[s.value for s in CircuitState]}")

    history = data.get("request_history", [])
    if not isinstance(history, list):
        raise ValueError("request_history must be a list of strings")

    return CircuitBreakerSnapshot(
        service=service,
        state=state,
        request_history=history,
        tripped_at_utc=data.get("tripped_at_utc"),
        trial_successes=int(data.get("trial_successes", 0)),
        trial_failures=int(data.get("trial_failures", 0)),
        original_requests_count=int(data.get("original_requests_count", 0)),
        retry_attempts_count=int(data.get("retry_attempts_count", 0)),
    )


def main(argv: Optional[List[str]] = None) -> int:
    """CLI contract runner for Google SRE Circuit Breaker Gate:

    Exit 0: Circuit CLOSED and retry budget within cap.
    Exit 1: Circuit OPEN / HALF_OPEN OR retry budget breached.
    Exit 2: Bad input / invalid JSON / schema error.
    """
    import argparse

    parser = argparse.ArgumentParser(
        description="Google SRE Ch. 21/22 Cascading Failure & Retry-Storm Circuit Breaker."
    )
    parser.add_argument("--state", required=True, help="Path to state JSON file or inline JSON string")
    parser.add_argument("--now", required=True, help="Explicit UTC timestamp ISO-8601 string (e.g. 2026-11-27T12:00:00Z)")
    parser.add_argument("--failure-threshold", type=float, default=DEFAULT_FAILURE_THRESHOLD, help="Failure rate threshold (default: 0.50)")
    parser.add_argument("--cooldown", type=float, default=DEFAULT_COOLDOWN_SECONDS, help="Cooldown period in seconds (default: 30.0)")
    parser.add_argument("--max-retry-ratio", type=float, default=DEFAULT_MAX_RETRY_RATIO, help="Max retry ratio budget (default: 0.10)")
    parser.add_argument("--json", action="store_true", help="Output structured JSON verdict")

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    # Parse --now
    try:
        now_utc = parse_utc_timestamp(args.now)
    except Exception as exc:
        sys.stderr.write(f"Error: Invalid --now timestamp: {exc}\n")
        return 2

    # Load state
    try:
        s_str = args.state.strip()
        if s_str.startswith("{"):
            raw_s = s_str
        else:
            raw_s = Path(args.state).read_text(encoding="utf-8")
        snapshot = load_state_json(raw_s)
    except Exception as exc:
        sys.stderr.write(f"Error loading --state: {exc}\n")
        return 2

    config = CircuitBreakerConfig(
        failure_rate_threshold=args.failure_threshold,
        cooldown_seconds=args.cooldown,
        max_retry_ratio=args.max_retry_ratio,
    )

    report = evaluate_circuit_breaker(snapshot=snapshot, now_utc=now_utc, config=config)

    out_dict = asdict(report)
    out_dict["initial_state"] = report.initial_state.value
    out_dict["current_state"] = report.current_state.value

    if args.json:
        print(json.dumps(out_dict, indent=2))
    else:
        badge = "🟢 CIRCUIT CLOSED" if report.passed else "❌ CIRCUIT OPEN / RETRY BUDGET BREACHED"
        print(f"[CIRCUIT-BREAKER] {badge} · Exit Code: {report.exit_code}")
        print(
            f"  • Service: {report.service} | State: {report.initial_state.value} -> {report.current_state.value} | "
            f"Decision: {report.decision}"
        )
        print(
            f"  • Invariants: Failures={report.failures_in_window}/{report.total_in_window} ({report.failure_rate:.1%}) | "
            f"Retry Ratio={report.retry_ratio:.3f} (Cap: {report.max_retry_ratio:.3f})"
        )
        if report.details:
            print("  • Diagnostic Details:")
            for d in report.details:
                print(f"     - {d}")

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
