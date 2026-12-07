#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google SRE Ch. 21 — Adaptive Client Throttling & Priority Load Shedding.

Implements canonical Google SRE overload defense primitives:
1. Client-Side Adaptive Throttling:
   P(reject) = max(0.0, (requests - K * accepts) / (requests + 1))
   where K defaults to 2.0 (configurable).
2. Server-Side Priority Load Shedding across Criticality Tiers:
   - CRITICAL_PLUS (Tier 0: vital user transactions, preserved at all costs)
   - CRITICAL (Tier 1: standard user operations)
   - SHEDDABLE (Tier 2: background reconciliation, deferred sync)
   - SHEDDABLE_PLUS (Tier 3: speculative prefetches, telemetry, shed first)

CLI Contract:
  Exit 0: Healthy / request admitted (zero shedding active).
  Exit 1: Overload shedding active (client throttled or request shed).
  Exit 2: Malformed JSON or invalid schema.
"""

from dataclasses import asdict, dataclass, field
from enum import Enum
import json
from pathlib import Path
import random
import sys
from typing import Any, Dict, List, Optional, Tuple


class CriticalityTier(str, Enum):
    CRITICAL_PLUS = "CRITICAL_PLUS"
    CRITICAL = "CRITICAL"
    SHEDDABLE = "SHEDDABLE"
    SHEDDABLE_PLUS = "SHEDDABLE_PLUS"


DEFAULT_K_MULTIPLIER = 2.0
DEFAULT_CPU_WATERMARK_PCT = 80.0
DEFAULT_LATENCY_WATERMARK_MS = 500.0


def calculate_rejection_probability(
    requests: int,
    accepts: int,
    k: float = DEFAULT_K_MULTIPLIER,
) -> float:
    """Calculates Google's canonical client-side rejection probability:

    P(reject) = max(0.0, (requests - K * accepts) / (requests + 1))
    """
    if requests < 0 or accepts < 0:
        raise ValueError("requests and accepts must be non-negative integers")
    if k <= 0.0:
        raise ValueError("k multiplier must be positive")

    p = (requests - (k * accepts)) / (requests + 1.0)
    return max(0.0, min(1.0, float(p)))


def should_client_throttle(
    requests: int,
    accepts: int,
    k: float = DEFAULT_K_MULTIPLIER,
    rng_seed: Optional[int] = None,
    random_val: Optional[float] = None,
) -> Tuple[bool, float]:
    """Evaluates whether an outgoing client request should be throttled.

    Returns (should_throttle, p_reject).
    """
    p_reject = calculate_rejection_probability(requests, accepts, k=k)
    if p_reject <= 0.0:
        return False, 0.0

    if random_val is not None:
        draw = random_val
    elif rng_seed is not None:
        draw = random.Random(rng_seed).random()
    else:
        draw = random.random()

    return draw < p_reject, p_reject


@dataclass
class ServerUtilization:
    current_concurrency: int
    max_concurrency: int
    cpu_utilization_pct: float
    cpu_watermark_pct: float = DEFAULT_CPU_WATERMARK_PCT
    latency_ms: float = 0.0
    latency_watermark_ms: float = DEFAULT_LATENCY_WATERMARK_MS


def evaluate_server_load_shedding(
    tier: CriticalityTier | str,
    utilization: ServerUtilization,
) -> Tuple[bool, str, int]:
    """Evaluates server-side load shedding for a given criticality tier.

    Returns: (should_shed, reason, severity_level 0..3)
    Severity Levels:
      0: Normal operating conditions -> Admit all.
      1: Mild overload (1 watermark breached) -> Shed SHEDDABLE_PLUS.
      2: Moderate overload (2 watermarks breached or concurrency > 1.25x max) -> Shed SHEDDABLE_PLUS and SHEDDABLE.
      3: Severe overload (3 watermarks breached or concurrency > 1.5x max) -> Shed SHEDDABLE_PLUS, SHEDDABLE, and CRITICAL.
      Catastrophic (> 2.0x max concurrency) -> Shed all including CRITICAL_PLUS.
    """
    if isinstance(tier, str):
        try:
            tier_enum = CriticalityTier(tier.upper())
        except ValueError:
            raise ValueError(f"Invalid criticality tier: '{tier}'. Valid: {[t.value for t in CriticalityTier]}")
    else:
        tier_enum = tier

    c_breached = utilization.current_concurrency > utilization.max_concurrency
    cpu_breached = utilization.cpu_utilization_pct > utilization.cpu_watermark_pct
    lat_breached = (
        utilization.latency_watermark_ms > 0
        and utilization.latency_ms > utilization.latency_watermark_ms
    )

    breaches = sum([c_breached, cpu_breached, lat_breached])

    # Check for catastrophic collapse
    if utilization.max_concurrency > 0 and utilization.current_concurrency >= 2.0 * utilization.max_concurrency:
        return True, "Catastrophic server collapse (concurrency >= 2.0x limit). All tiers shed.", 4

    if breaches == 0:
        return False, "Server healthy within watermarks. Request admitted.", 0

    # Severe overload (breaches >= 3 or concurrency >= 1.5x limit)
    if breaches >= 3 or (utilization.max_concurrency > 0 and utilization.current_concurrency >= 1.5 * utilization.max_concurrency):
        if tier_enum in (CriticalityTier.SHEDDABLE_PLUS, CriticalityTier.SHEDDABLE, CriticalityTier.CRITICAL):
            return True, f"Severe overload: Shedding {tier_enum.value} traffic.", 3
        return False, f"Severe overload: Preserving top-tier {tier_enum.value} traffic.", 3

    # Moderate overload (breaches == 2 or concurrency >= 1.25x limit)
    if breaches == 2 or (utilization.max_concurrency > 0 and utilization.current_concurrency >= 1.25 * utilization.max_concurrency):
        if tier_enum in (CriticalityTier.SHEDDABLE_PLUS, CriticalityTier.SHEDDABLE):
            return True, f"Moderate overload: Shedding {tier_enum.value} traffic.", 2
        return False, f"Moderate overload: Preserving {tier_enum.value} traffic.", 2

    # Mild overload (1 breach)
    if tier_enum == CriticalityTier.SHEDDABLE_PLUS:
        return True, "Mild overload: Shedding SHEDDABLE_PLUS traffic.", 1
    return False, f"Mild overload: Preserving {tier_enum.value} traffic.", 1


@dataclass
class LoadShedderReport:
    service: str
    passed: bool
    exit_code: int
    decision: str
    client_throttling_active: bool
    client_p_reject: float
    client_throttled: bool
    server_shedding_active: bool
    server_request_shed: bool
    details: List[str] = field(default_factory=list)


def evaluate_load_shedder(
    telemetry: Dict[str, Any],
    rng_seed: Optional[int] = None,
    random_val: Optional[float] = None,
) -> LoadShedderReport:
    """Consolidated evaluation of client adaptive throttling and server load shedding."""
    service = telemetry.get("service", "unknown_service")
    details: List[str] = []

    client_spec = telemetry.get("client_adaptive_throttling")
    server_spec = telemetry.get("server_load_shedding")

    if not client_spec and not server_spec:
        raise ValueError("Telemetry must contain at least one of 'client_adaptive_throttling' or 'server_load_shedding'")

    client_throttled = False
    client_active = False
    p_reject = 0.0

    if client_spec:
        reqs = int(client_spec["requests"])
        accs = int(client_spec["accepts"])
        k = float(client_spec.get("k_multiplier", DEFAULT_K_MULTIPLIER))
        throttled, p_reject = should_client_throttle(
            requests=reqs,
            accepts=accs,
            k=k,
            rng_seed=rng_seed,
            random_val=random_val,
        )
        client_active = p_reject > 0.0
        client_throttled = throttled
        if client_active:
            details.append(
                f"Client adaptive throttling active: P(reject)={p_reject:.4f} (requests={reqs}, accepts={accs}, K={k})"
            )
            if throttled:
                details.append("Outgoing client request throttled (dropped) by adaptive formula.")
        else:
            details.append(f"Client adaptive throttling healthy: P(reject)=0.0 (accepts={accs} >= requests/K)")

    server_active = False
    server_shed = False

    if server_spec:
        cur_c = int(server_spec["current_concurrency"])
        max_c = int(server_spec["max_concurrency"])
        cpu_pct = float(server_spec.get("cpu_utilization_pct", 0.0))
        cpu_wm = float(server_spec.get("cpu_watermark_pct", DEFAULT_CPU_WATERMARK_PCT))
        lat_ms = float(server_spec.get("latency_ms", 0.0))
        lat_wm = float(server_spec.get("latency_watermark_ms", DEFAULT_LATENCY_WATERMARK_MS))
        tier_str = server_spec.get("request_tier", CriticalityTier.CRITICAL.value)

        util = ServerUtilization(
            current_concurrency=cur_c,
            max_concurrency=max_c,
            cpu_utilization_pct=cpu_pct,
            cpu_watermark_pct=cpu_wm,
            latency_ms=lat_ms,
            latency_watermark_ms=lat_wm,
        )

        shed, s_reason, sev = evaluate_server_load_shedding(tier=tier_str, utilization=util)
        server_active = sev > 0
        server_shed = shed
        details.append(f"Server load shedding (Severity {sev}): {s_reason}")

    # Decision rule:
    # Exit 0 if healthy/admitted (neither client throttled nor server shed, and zero active shedding)
    # Exit 1 if active shedding or dropped request
    shedding_triggered = client_throttled or server_shed or client_active or server_active
    exit_code = 1 if shedding_triggered else 0
    decision = "OVERLOAD_SHEDDING_ACTIVE" if shedding_triggered else "ADMITTED_HEALTHY"

    return LoadShedderReport(
        service=service,
        passed=(exit_code == 0),
        exit_code=exit_code,
        decision=decision,
        client_throttling_active=client_active,
        client_p_reject=p_reject,
        client_throttled=client_throttled,
        server_shedding_active=server_active,
        server_request_shed=server_shed,
        details=details,
    )


def main(argv: Optional[List[str]] = None) -> int:
    """CLI contract runner for Google SRE Load Shedder & Adaptive Throttling:

    Exit 0: Healthy / request admitted.
    Exit 1: Overload shedding active or request throttled/shed.
    Exit 2: Invalid JSON or schema error.
    """
    import argparse

    parser = argparse.ArgumentParser(
        description="Google SRE Ch. 21 Adaptive Client Throttling & Priority Load Shedding."
    )
    parser.add_argument("--telemetry", required=True, help="Path to telemetry JSON file or inline JSON string")
    parser.add_argument("--rng-seed", type=int, help="Deterministic PRNG seed for testing")
    parser.add_argument("--random-val", type=float, help="Explicit deterministic random draw [0.0, 1.0)")
    parser.add_argument("--json", action="store_true", help="Output structured JSON verdict")

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    try:
        t_str = args.telemetry.strip()
        if t_str.startswith("{"):
            raw_t = t_str
        else:
            raw_t = Path(args.telemetry).read_text(encoding="utf-8")
        data = json.loads(raw_t)
        if not isinstance(data, dict):
            raise ValueError("Telemetry payload must be a JSON object")

        report = evaluate_load_shedder(
            telemetry=data,
            rng_seed=args.rng_seed,
            random_val=args.random_val,
        )
    except Exception as exc:
        sys.stderr.write(f"Error loading --telemetry: {exc}\n")
        return 2

    out_dict = asdict(report)
    if args.json:
        print(json.dumps(out_dict, indent=2))
    else:
        badge = "🟢 ADMITTED HEALTHY" if report.passed else "⚠️ OVERLOAD SHEDDING ACTIVE"
        print(f"[LOAD-SHEDDER] {badge} · Exit Code: {report.exit_code}")
        print(f"  • Service: {report.service} | Decision: {report.decision}")
        if report.details:
            print("  • Telemetry Invariants:")
            for d in report.details:
                print(f"     - {d}")

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
