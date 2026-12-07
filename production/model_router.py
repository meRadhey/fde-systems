#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google SRE Live Model Router, Latency & FinOps Cost Governor.

Enforces Google SRE production runtime governance across AI model selection:
1. Dynamic Task-to-Tier Mapping & Safe Downgrades:
   - Maps task categories (RECON, LINT_TEST -> flash_lite; SERVICE_IMPL -> flash;
     HIGH_RISK_DESIGN -> pro) to canonical model tiers.
   - Restricts heavy 'pro' tier to remaining budget ratio >= 0.15 unless authorized override.
   - Downgrades heavy/slow models to faster/cheaper tier when budget is low or latency degrades.
   - Emits BLOCK_AND_RESET when hard limits (budget exhausted, deadline expired,
     critical burn rate, extreme overload) are breached.
2. Latency, Deadline & Overload Protection:
   - Evaluates observed p95 latency against max_p95_latency_ms.
   - Evaluates deadline_utc against injected now_utc (+00:00 UTC).
   - Evaluates client rejection probability (Google SRE adaptive throttling) and server CPU.
   - Evaluates multi-window SLO burn rates.
3. Atomic Reset & State Persistence:
   - When --apply-reset is set, persists effective_model and reset metadata
     atomically (tmp + fsync + os.replace) to .citc/active_session.json.
4. Deterministic POSIX Exit Codes:
   - Exit 0: Route permitted and healthy.
   - Exit 1: Policy/budget/latency/overload/SLO breach or BLOCK_AND_RESET.
   - Exit 2: Missing/corrupt policy, corrupt JSON/JSONL, unknown model, or invalid now_utc.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from production.session_cost import (
    DEFAULT_MAX_BUDGET_USD,
    MODEL_PRICING_CATALOG,
    compute_session_cost,
    resolve_model_tier,
)

DEFAULT_POLICY_PATH = "production/model_routing_policy.json"
DEFAULT_SESSION_FILE = ".citc/active_session.json"
DEFAULT_LEDGER_FILE = ".citc/session_usage.jsonl"

CANONICAL_TIERS = frozenset({"flash_lite", "flash", "pro"})


def parse_utc_timestamp(ts: str) -> datetime:
    """Parses ISO-8601 UTC timestamp string into timezone-aware datetime."""
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"Invalid timestamp string: {ts!r}")
    normalized = ts.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must include explicit timezone (+00:00 UTC), got naive: {ts!r}")
    return dt.astimezone(timezone.utc)


def atomic_write_json(target_path: Path, data: Dict[str, Any]) -> None:
    """Writes JSON data atomically using tmp file, fsync, and os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(f".tmp.{os.getpid()}_{time.monotonic_ns()}")
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, target_path)


@dataclass(frozen=True)
class RoutingPolicy:
    """Structured model routing policy with strict bounds."""

    schema_version: str
    task_to_tier: Dict[str, str]
    tier_to_default_model: Dict[str, str]
    max_p95_latency_ms: float
    max_burn_rate: float
    min_budget_remaining_ratio_for_pro: float
    max_client_rejection_probability: float
    block_and_reset_rejection_probability: float
    max_server_cpu_pct: float
    raw_dict: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> RoutingPolicy:
        if not isinstance(data, dict):
            raise ValueError("Policy root must be a JSON object")
        schema_version = data.get("schema_version")
        if not schema_version or not isinstance(schema_version, str):
            raise ValueError("Missing or invalid schema_version")

        task_to_tier = data.get("task_to_tier")
        if not isinstance(task_to_tier, dict) or not task_to_tier:
            raise ValueError("Missing or invalid task_to_tier mapping")

        tier_to_default_model = data.get("tier_to_default_model")
        if not isinstance(tier_to_default_model, dict) or not tier_to_default_model:
            raise ValueError("Missing or invalid tier_to_default_model mapping")

        slo = data.get("slo_and_latency_ceilings", {})
        if not isinstance(slo, dict):
            raise ValueError("slo_and_latency_ceilings must be an object")

        max_p95 = float(slo.get("max_p95_latency_ms", 5000.0))
        max_burn = float(slo.get("max_burn_rate", 6.0))
        min_pro_ratio = float(slo.get("min_budget_remaining_ratio_for_pro", 0.15))

        overload = data.get("overload_shedding_caps", {})
        if not isinstance(overload, dict):
            raise ValueError("overload_shedding_caps must be an object")

        max_p_reject = float(overload.get("max_client_rejection_probability", 0.50))
        block_p_reject = float(overload.get("block_and_reset_rejection_probability", 0.80))
        max_cpu = float(overload.get("max_server_cpu_pct", 85.0))

        # Safe bounds verification
        bounds = data.get("safe_bounds", {})
        if bounds:
            if not (0.0 <= min_pro_ratio <= 1.0):
                raise ValueError(f"min_budget_remaining_ratio_for_pro {min_pro_ratio} out of bounds [0.0, 1.0]")
            if max_p95 <= 0.0 or max_p95 > bounds.get("latency_ms_max", 60000.0):
                raise ValueError(f"max_p95_latency_ms {max_p95} out of bounds")
            if max_burn <= 0.0 or max_burn > bounds.get("burn_rate_max", 100.0):
                raise ValueError(f"max_burn_rate {max_burn} out of bounds")

        return cls(
            schema_version=schema_version,
            task_to_tier=task_to_tier,
            tier_to_default_model=tier_to_default_model,
            max_p95_latency_ms=max_p95,
            max_burn_rate=max_burn,
            min_budget_remaining_ratio_for_pro=min_pro_ratio,
            max_client_rejection_probability=max_p_reject,
            block_and_reset_rejection_probability=block_p_reject,
            max_server_cpu_pct=max_cpu,
            raw_dict=data,
        )


@dataclass(frozen=True)
class RouterDecisionReport:
    """Complete evaluation report from Model Router & Cost/Latency Governor."""

    decision: str  # "PERMITTED" | "DOWNGRADED" | "BLOCK_AND_RESET"
    requested_model: str
    effective_model: str
    requested_tier: str
    effective_tier: str
    task_category: str
    exit_code: int  # 0, 1, or 2
    budget_remaining_ratio: float
    total_cost_usd: str
    max_budget_usd: str
    p95_latency_ms: float
    burn_rate: float
    client_rejection_probability: float
    deadline_expired: bool
    reasons: List[str]
    labels: Dict[str, str] = field(default_factory=dict)
    applied_reset: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "decision": self.decision,
            "requested_model": self.requested_model,
            "effective_model": self.effective_model,
            "requested_tier": self.requested_tier,
            "effective_tier": self.effective_tier,
            "task_category": self.task_category,
            "exit_code": self.exit_code,
            "budget_remaining_ratio": round(self.budget_remaining_ratio, 4),
            "total_cost_usd": self.total_cost_usd,
            "max_budget_usd": self.max_budget_usd,
            "p95_latency_ms": round(self.p95_latency_ms, 2),
            "burn_rate": round(self.burn_rate, 4),
            "client_rejection_probability": round(self.client_rejection_probability, 4),
            "deadline_expired": self.deadline_expired,
            "reasons": self.reasons,
            "labels": self.labels,
            "applied_reset": self.applied_reset,
        }


def load_policy(policy_path: Path) -> RoutingPolicy:
    """Loads and validates model routing policy JSON file."""
    if not policy_path.is_file():
        raise FileNotFoundError(f"Routing policy file not found: {policy_path}")
    try:
        with open(policy_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return RoutingPolicy.from_dict(data)
    except Exception as e:
        raise ValueError(f"Corrupt or invalid routing policy: {e}") from e


def canonicalize_tier(raw_tier: Optional[str]) -> str:
    """Normalizes tier string into canonical form: flash_lite, flash, or pro."""
    if not raw_tier:
        return "flash"
    clean = raw_tier.strip().lower().replace("-", "_")
    if clean in CANONICAL_TIERS:
        return clean
    if "lite" in clean:
        return "flash_lite"
    if "pro" in clean:
        return "pro"
    return "flash"


def evaluate_model_route(
    requested_model: str,
    task_category: str,
    now_utc: datetime,
    policy: RoutingPolicy,
    ledger_path: Optional[Path] = None,
    max_budget_usd: Decimal = DEFAULT_MAX_BUDGET_USD,
    observed_p95_latency_ms: float = 0.0,
    deadline_utc: Optional[datetime] = None,
    burn_rate: float = 0.0,
    client_rejection_probability: float = 0.0,
    server_cpu_pct: float = 0.0,
    override_authorized: bool = False,
    active_session_path: Optional[Path] = None,
    apply_reset: bool = False,
) -> RouterDecisionReport:
    """Evaluates live model routing request against cost, latency, SLO and overload invariants."""
    # Strict validation of now_utc
    if not isinstance(now_utc, datetime):
        raise ValueError(f"now_utc must be a datetime instance, got {type(now_utc)}")
    if now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware (+00:00 UTC)")

    # Validate model identifier
    tier_raw = resolve_model_tier(requested_model)
    if tier_raw is None:
        raise ValueError(f"Unknown or unrecognized model identifier: {requested_model!r}")
    requested_tier = canonicalize_tier(tier_raw)

    # Validate task_category if known
    configured_task_tier = policy.task_to_tier.get(task_category)
    base_tier = configured_task_tier if configured_task_tier else requested_tier
    base_tier = canonicalize_tier(base_tier)

    # 1. Cost & Budget evaluation from ledger
    cost_usd = Decimal("0.00")
    remaining_ratio = 1.0
    budget_breached = False
    ledger_integrity_compromised = False

    if ledger_path and ledger_path.exists():
        cost_report = compute_session_cost(ledger_path=ledger_path, max_budget_usd=max_budget_usd)
        if cost_report.exit_code == 2:
            raise ValueError(f"Usage ledger corrupt or invalid at {ledger_path}")
        cost_usd = Decimal(cost_report.cost_usd)
        ledger_integrity_compromised = not cost_report.integrity_verified
        budget_breached = cost_report.budget_breached and cost_report.integrity_verified
        if max_budget_usd > 0:
            rem = (max_budget_usd - cost_usd) / max_budget_usd
            remaining_ratio = max(0.0, min(1.0, float(rem)))
        else:
            remaining_ratio = 0.0

    # 2. Check for Hard Breaches (Mandatory BLOCK_AND_RESET)
    reasons: List[str] = []
    hard_block = False

    # Deadline expiration
    deadline_expired = False
    if deadline_utc is not None:
        if not isinstance(deadline_utc, datetime) or deadline_utc.tzinfo is None:
            raise ValueError("deadline_utc must be a timezone-aware datetime")
        if now_utc >= deadline_utc:
            deadline_expired = True
            hard_block = True
            reasons.append(f"Session deadline expired: {now_utc.isoformat()} >= {deadline_utc.isoformat()}")

    # Ledger integrity compromised
    if ledger_integrity_compromised:
        hard_block = True
        reasons.append(f"Session usage ledger hash-chain integrity compromised at {ledger_path}")

    # Monetary budget exhausted
    if budget_breached or remaining_ratio <= 0.0:
        hard_block = True
        reasons.append(f"Monetary budget cap breached: spent ${cost_usd} USD >= cap ${max_budget_usd} USD")

    # Extreme client rejection probability
    if client_rejection_probability >= policy.block_and_reset_rejection_probability:
        hard_block = True
        reasons.append(
            f"Extreme client throttling rejection probability: {client_rejection_probability:.2f} >= "
            f"{policy.block_and_reset_rejection_probability:.2f}"
        )

    # Extreme SLO burn rate
    if burn_rate >= (policy.max_burn_rate * 2.4):  # e.g., 14.4x Tier 1 burn rate
        hard_block = True
        reasons.append(f"Critical multi-window SLO burn rate breach: {burn_rate:.2f}x >= 14.4x")

    if hard_block:
        effective_tier = "flash_lite"
        effective_model = policy.tier_to_default_model.get("flash_lite", "gemini-3.5-flash-lite")
        decision = "BLOCK_AND_RESET"
        exit_code = 1

        applied = False
        if apply_reset and active_session_path:
            reset_payload = {
                "session_state": "BLOCKED_AND_RESET",
                "effective_model": effective_model,
                "effective_tier": effective_tier,
                "reset_timestamp_utc": now_utc.isoformat(),
                "cost_usd": str(cost_usd),
                "reasons": reasons,
            }
            atomic_write_json(active_session_path, reset_payload)
            applied = True

        labels = {
            "service": "production",
            "gate": "model_router",
            "exit_code": "1",
            "tier": effective_tier,
            "route_decision": decision,
        }
        return RouterDecisionReport(
            decision=decision,
            requested_model=requested_model,
            effective_model=effective_model,
            requested_tier=requested_tier,
            effective_tier=effective_tier,
            task_category=task_category,
            exit_code=exit_code,
            budget_remaining_ratio=remaining_ratio,
            total_cost_usd=str(cost_usd),
            max_budget_usd=str(max_budget_usd),
            p95_latency_ms=observed_p95_latency_ms,
            burn_rate=burn_rate,
            client_rejection_probability=client_rejection_probability,
            deadline_expired=deadline_expired,
            reasons=reasons,
            labels=labels,
            applied_reset=applied,
        )

    # 3. Soft Degradation & Admission Downgrades
    effective_tier = base_tier
    downgraded = False

    # Check Pro budget ratio invariant
    if effective_tier == "pro" and remaining_ratio < policy.min_budget_remaining_ratio_for_pro and not override_authorized:
        effective_tier = "flash"
        downgraded = True
        reasons.append(
            f"Budget remaining ratio ({remaining_ratio:.1%}) < threshold "
            f"({policy.min_budget_remaining_ratio_for_pro:.1%}): downgraded 'pro' -> 'flash'"
        )

    # Check observed p95 latency ceiling
    if observed_p95_latency_ms > policy.max_p95_latency_ms:
        if effective_tier == "pro":
            effective_tier = "flash"
            downgraded = True
            reasons.append(
                f"Observed p95 latency {observed_p95_latency_ms:.1f}ms > ceiling "
                f"{policy.max_p95_latency_ms:.1f}ms: downgraded 'pro' -> 'flash'"
            )
        elif effective_tier == "flash":
            effective_tier = "flash_lite"
            downgraded = True
            reasons.append(
                f"Observed p95 latency {observed_p95_latency_ms:.1f}ms > ceiling "
                f"{policy.max_p95_latency_ms:.1f}ms: downgraded 'flash' -> 'flash_lite'"
            )

    # Check client throttling rejection probability
    if client_rejection_probability > policy.max_client_rejection_probability:
        if effective_tier in {"pro", "flash"}:
            effective_tier = "flash_lite"
            downgraded = True
            reasons.append(
                f"Client rejection probability {client_rejection_probability:.2f} > ceiling "
                f"{policy.max_client_rejection_probability:.2f}: degraded to 'flash_lite'"
            )

    # Check server CPU watermark
    if server_cpu_pct > policy.max_server_cpu_pct:
        if effective_tier != "flash_lite":
            effective_tier = "flash_lite"
            downgraded = True
            reasons.append(
                f"Server CPU utilization {server_cpu_pct:.1f}% > watermark "
                f"{policy.max_server_cpu_pct:.1f}%: degraded to 'flash_lite'"
            )

    # Check SLO burn rate ceiling
    if burn_rate > policy.max_burn_rate:
        if effective_tier == "pro":
            effective_tier = "flash"
            downgraded = True
            reasons.append(
                f"SLO burn rate {burn_rate:.2f}x > threshold {policy.max_burn_rate:.2f}x: downgraded 'pro' -> 'flash'"
            )

    if downgraded:
        decision = "DOWNGRADED"
        effective_model = policy.tier_to_default_model.get(effective_tier, "gemini-3.8-flash")
        exit_code = 0
    else:
        decision = "PERMITTED"
        effective_model = requested_model
        exit_code = 0

    applied = False
    if apply_reset and active_session_path:
        session_payload = {
            "session_state": "ACTIVE",
            "effective_model": effective_model,
            "effective_tier": effective_tier,
            "last_route_utc": now_utc.isoformat(),
            "cost_usd": str(cost_usd),
            "reasons": reasons,
        }
        atomic_write_json(active_session_path, session_payload)
        applied = True

    labels = {
        "service": "production",
        "gate": "model_router",
        "exit_code": str(exit_code),
        "tier": effective_tier,
        "route_decision": decision,
    }

    return RouterDecisionReport(
        decision=decision,
        requested_model=requested_model,
        effective_model=effective_model,
        requested_tier=requested_tier,
        effective_tier=effective_tier,
        task_category=task_category,
        exit_code=exit_code,
        budget_remaining_ratio=remaining_ratio,
        total_cost_usd=str(cost_usd),
        max_budget_usd=str(max_budget_usd),
        p95_latency_ms=observed_p95_latency_ms,
        burn_rate=burn_rate,
        client_rejection_probability=client_rejection_probability,
        deadline_expired=deadline_expired,
        reasons=reasons,
        labels=labels,
        applied_reset=applied,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="model_router",
        description="Google SRE Live Model Router, Latency & FinOps Cost Governor",
    )
    parser.add_argument("--requested-model", type=str, required=True, help="Requested model ID")
    parser.add_argument("--task-category", type=str, default="SERVICE_IMPL", help="Task category (RECON, LINT_TEST, SERVICE_IMPL, HIGH_RISK_DESIGN)")
    parser.add_argument("--policy", type=str, default=DEFAULT_POLICY_PATH, help="Path to model_routing_policy.json")
    parser.add_argument("--ledger", type=str, default=DEFAULT_LEDGER_FILE, help="Path to session_usage.jsonl")
    parser.add_argument("--session-file", type=str, default=DEFAULT_SESSION_FILE, help="Path to active_session.json")
    parser.add_argument("--now", type=str, default=None, help="Injected now_utc timestamp (+00:00 UTC)")
    parser.add_argument("--deadline", type=str, default=None, help="Session deadline UTC timestamp (+00:00 UTC)")
    parser.add_argument("--max-budget-usd", type=str, default="2.00", help="Session budget limit in USD")
    parser.add_argument("--p95-latency-ms", type=float, default=0.0, help="Observed p95 latency in ms")
    parser.add_argument("--burn-rate", type=float, default=0.0, help="Observed SLO burn rate")
    parser.add_argument("--p-reject", type=float, default=0.0, help="Client rejection probability")
    parser.add_argument("--cpu-pct", type=float, default=0.0, help="Server CPU utilization percentage")
    parser.add_argument("--override-authorized", action="store_true", help="Authorize override for Pro tier")
    parser.add_argument("--apply-reset", action="store_true", help="Persist decision to active_session.json")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")

    args = parser.parse_args(argv)

    # 1. Parse and validate now_utc
    if not args.now:
        print("Error: --now argument is required for deterministic execution", file=sys.stderr)
        return 2

    try:
        now_utc = parse_utc_timestamp(args.now)
    except Exception as e:
        print(f"Error parsing --now timestamp: {e}", file=sys.stderr)
        return 2

    # 2. Parse deadline if provided
    deadline_utc = None
    if args.deadline:
        try:
            deadline_utc = parse_utc_timestamp(args.deadline)
        except Exception as e:
            print(f"Error parsing --deadline timestamp: {e}", file=sys.stderr)
            return 2

    # 3. Parse budget
    try:
        max_budget = Decimal(str(args.max_budget_usd))
        if max_budget < 0:
            raise ValueError("max_budget_usd must be non-negative")
    except Exception as e:
        print(f"Error parsing --max-budget-usd: {e}", file=sys.stderr)
        return 2

    # 4. Resolve repo root & load policy
    repo_root = Path.cwd()
    if ".citc" in repo_root.parts:
        idx = repo_root.parts.index(".citc")
        repo_root = Path(*repo_root.parts[:idx])

    policy_path = Path(args.policy)
    if not policy_path.is_absolute():
        policy_path = repo_root / policy_path

    try:
        policy = load_policy(policy_path)
    except Exception as e:
        print(f"Error loading policy: {e}", file=sys.stderr)
        return 2

    ledger_path = Path(args.ledger)
    if not ledger_path.is_absolute():
        ledger_path = repo_root / ledger_path

    session_path = Path(args.session_file)
    if not session_path.is_absolute():
        session_path = repo_root / session_path

    # 5. Evaluate Route
    try:
        report = evaluate_model_route(
            requested_model=args.requested_model,
            task_category=args.task_category,
            now_utc=now_utc,
            policy=policy,
            ledger_path=ledger_path if ledger_path.exists() else None,
            max_budget_usd=max_budget,
            observed_p95_latency_ms=args.p95_latency_ms,
            deadline_utc=deadline_utc,
            burn_rate=args.burn_rate,
            client_rejection_probability=args.p_reject,
            server_cpu_pct=args.cpu_pct,
            override_authorized=args.override_authorized,
            active_session_path=session_path,
            apply_reset=args.apply_reset,
        )
    except ValueError as e:
        print(f"Error evaluating route: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"Unexpected error: {e}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        badge = "🟢 ROUTE PERMITTED" if report.decision == "PERMITTED" else ("🟡 MODEL DOWNGRADED" if report.decision == "DOWNGRADED" else "🔴 BLOCK AND RESET")
        print(f"[MODEL-ROUTER] {badge} · Exit Code: {report.exit_code}")
        print(f"  • Decision: {report.decision} | Task: {report.task_category}")
        print(f"  • Requested: {report.requested_model} ({report.requested_tier}) -> Effective: {report.effective_model} ({report.effective_tier})")
        print(f"  • Cost: ${report.total_cost_usd} / Cap: ${report.max_budget_usd} (Remaining: {report.budget_remaining_ratio:.1%})")
        print(f"  • Latency: p95={report.p95_latency_ms:.1f}ms | Burn Rate: {report.burn_rate:.2f}x | P(Reject): {report.client_rejection_probability:.2f}")
        if report.reasons:
            print("  • Diagnostic Details:")
            for r in report.reasons:
                print(f"     - {r}")

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
