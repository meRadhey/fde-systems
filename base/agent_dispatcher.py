# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""base.agent_dispatcher: 80/20 Deterministic-First Runtime Dispatcher.

Enforces the 80/20 invariant across control plane and all services/* bots/agents:
1. 80% of workflows are short-circuited deterministically via Python rule/validator
   hooks (0 LLM tokens, tier="deterministic_0_token", decision="SHORT_CIRCUIT_DETERMINISTIC", Exit 0).
2. Remaining <= 20% LLM calls are routed via production.model_router policy:
   - RECON / LINT_TEST -> flash_lite
   - SERVICE_IMPL -> flash
   - HIGH_RISK_DESIGN -> pro (ONLY when remaining budget >= 15% and explicit justification provided)
3. Enforces bounded retry budget (max_retries <= 2, retry_budget_ratio <= 0.10)
   and per-hop deadline_utc propagation (abort immediately if expired -> Exit 1).
4. Atomically records dispatch outcome to .citc/session_usage.jsonl and syncs active_session.json.
5. Static AST bypass scanner (scan_services_for_unguarded_llm_calls) rejects raw LLM imports.
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from base.trace import get_current_span
from production.model_router import (
    RouterDecisionReport,
    RoutingPolicy,
    evaluate_model_route,
    load_policy,
)
from production.session_cost import (
    append_turn_usage,
    attribute_span_cost,
    compute_session_cost,
)

VALID_DECISIONS = frozenset({
    "SHORT_CIRCUIT_DETERMINISTIC",
    "ROUTED_LLM",
    "BLOCK_AND_RESET",
})

MAX_DISPATCH_HOPS = 3
MAX_RETRIES_LIMIT = 2
MAX_RETRY_BUDGET_RATIO = 0.10
MIN_PRO_BUDGET_RATIO = 0.15


@dataclass(frozen=True)
class DispatchResult:
    service: str
    decision: str  # SHORT_CIRCUIT_DETERMINISTIC | ROUTED_LLM | BLOCK_AND_RESET
    exit_code: int  # 0 = allowed/short-circuited, 1 = blocked/budget breach, 2 = error/corrupt
    tokens_consumed: int
    tier: str  # deterministic_0_token | flash_lite | flash | pro
    selected_model: str
    hop_count: int
    duration_ms: float
    details: str
    timestamp_utc: str
    cost_usd: Decimal = Decimal("0")
    retry_count: int = 0

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["cost_usd"] = str(self.cost_usd)
        return d


def dispatch_request(
    service: str,
    intent: str,
    repo_root: Optional[Path] = None,
    deterministic_hook: Optional[Callable[[], Tuple[bool, str]]] = None,
    current_hop: int = 1,
    task_type: Optional[str] = None,
    estimated_input_tokens: int = 500,
    estimated_output_tokens: int = 200,
    requires_tools: bool = False,
    now_utc: Optional[datetime] = None,
    deadline_utc: Optional[datetime] = None,
    max_retries: int = MAX_RETRIES_LIMIT,
    retry_count: int = 0,
    retry_budget_ratio: float = MAX_RETRY_BUDGET_RATIO,
    justification: Optional[str] = None,
) -> DispatchResult:
    """80/20 Runtime Dispatch entrypoint."""
    t0_ns = time.monotonic_ns()
    ts = now_utc or datetime.now(timezone.utc)
    ts_iso = ts.isoformat()
    root = repo_root or Path(__file__).resolve().parent.parent

    # 1. Enforce Per-Hop Deadline
    if deadline_utc is not None:
        if not isinstance(deadline_utc, datetime) or deadline_utc.tzinfo is None:
            dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
            res = DispatchResult(
                service=service,
                decision="BLOCK_AND_RESET",
                exit_code=2,
                tokens_consumed=0,
                tier="deterministic_0_token",
                selected_model="none",
                hop_count=current_hop,
                duration_ms=round(dur_ms, 2),
                details="deadline_utc must be a timezone-aware datetime",
                timestamp_utc=ts_iso,
                cost_usd=Decimal("0"),
                retry_count=retry_count,
            )
            _record_usage(root, res, ts)
            return res

        if ts >= deadline_utc:
            dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
            res = DispatchResult(
                service=service,
                decision="BLOCK_AND_RESET",
                exit_code=1,
                tokens_consumed=0,
                tier="deterministic_0_token",
                selected_model="none",
                hop_count=current_hop,
                duration_ms=round(dur_ms, 2),
                details=f"Per-hop deadline expired: {ts.isoformat()} >= {deadline_utc.isoformat()}",
                timestamp_utc=ts_iso,
                cost_usd=Decimal("0"),
                retry_count=retry_count,
            )
            _record_usage(root, res, ts)
            return res

    # 2. Enforce Hop Limit
    if current_hop > MAX_DISPATCH_HOPS:
        dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
        res = DispatchResult(
            service=service,
            decision="BLOCK_AND_RESET",
            exit_code=1,
            tokens_consumed=0,
            tier="deterministic_0_token",
            selected_model="none",
            hop_count=current_hop,
            duration_ms=round(dur_ms, 2),
            details=f"Hop limit breached: current_hop={current_hop} > {MAX_DISPATCH_HOPS}",
            timestamp_utc=ts_iso,
            cost_usd=Decimal("0"),
            retry_count=retry_count,
        )
        _record_usage(root, res, ts)
        return res

    # 3. Enforce Bounded Retry Budget
    effective_max_retries = min(max_retries, MAX_RETRIES_LIMIT)
    if retry_count > effective_max_retries:
        dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
        res = DispatchResult(
            service=service,
            decision="BLOCK_AND_RESET",
            exit_code=1,
            tokens_consumed=0,
            tier="deterministic_0_token",
            selected_model="none",
            hop_count=current_hop,
            duration_ms=round(dur_ms, 2),
            details=f"Retry budget exceeded: retry_count={retry_count} > max_retries={effective_max_retries}",
            timestamp_utc=ts_iso,
            cost_usd=Decimal("0"),
            retry_count=retry_count,
        )
        _record_usage(root, res, ts)
        return res

    if current_hop > 1 and retry_count > 0:
        observed_retry_ratio = retry_count / float(current_hop)
        if observed_retry_ratio > retry_budget_ratio:
            dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
            res = DispatchResult(
                service=service,
                decision="BLOCK_AND_RESET",
                exit_code=1,
                tokens_consumed=0,
                tier="deterministic_0_token",
                selected_model="none",
                hop_count=current_hop,
                duration_ms=round(dur_ms, 2),
                details=f"Retry storm budget ratio exceeded: {observed_retry_ratio:.2f} > {retry_budget_ratio:.2f}",
                timestamp_utc=ts_iso,
                cost_usd=Decimal("0"),
                retry_count=retry_count,
            )
            _record_usage(root, res, ts)
            return res

    # 4. Deterministic Short-Circuit Gate (80% path)
    if deterministic_hook:
        try:
            can_short_circuit, explanation = deterministic_hook()
            if can_short_circuit:
                dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
                res = DispatchResult(
                    service=service,
                    decision="SHORT_CIRCUIT_DETERMINISTIC",
                    exit_code=0,
                    tokens_consumed=0,
                    tier="deterministic_0_token",
                    selected_model="none",
                    hop_count=current_hop,
                    duration_ms=round(dur_ms, 2),
                    details=f"Short-circuited deterministically: {explanation}",
                    timestamp_utc=ts_iso,
                    cost_usd=Decimal("0"),
                    retry_count=retry_count,
                )
                _record_usage(root, res, ts)
                return res
        except Exception as exc:
            dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
            res = DispatchResult(
                service=service,
                decision="BLOCK_AND_RESET",
                exit_code=2,
                tokens_consumed=0,
                tier="deterministic_0_token",
                selected_model="none",
                hop_count=current_hop,
                duration_ms=round(dur_ms, 2),
                details=f"Deterministic validator hook exception: {exc}",
                timestamp_utc=ts_iso,
                cost_usd=Decimal("0"),
                retry_count=retry_count,
            )
            _record_usage(root, res, ts)
            return res
    elif task_type in ("DETERMINISTIC", "AST", "REGEX", "SCHEMA"):
        dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
        res = DispatchResult(
            service=service,
            decision="SHORT_CIRCUIT_DETERMINISTIC",
            exit_code=0,
            tokens_consumed=0,
            tier="deterministic_0_token",
            selected_model="none",
            hop_count=current_hop,
            duration_ms=round(dur_ms, 2),
            details=f"Short-circuited deterministically: {task_type} handler",
            timestamp_utc=ts_iso,
            cost_usd=Decimal("0"),
            retry_count=retry_count,
        )
        _record_usage(root, res, ts)
        return res

    # 5. LLM Route (<= 20% path)
    if task_type in ("RECON", "LINT_TEST", "SERVICE_IMPL", "HIGH_RISK_DESIGN"):
        resolved_category = task_type
    else:
        resolved_category = _map_to_category(task_type or intent)

    policy_path = root / "production" / "model_routing_policy.json"
    ledger_path = root / ".citc" / "session_usage.jsonl"
    session_file = root / ".citc" / "active_session.json"

    # Enforce HIGH_RISK_DESIGN Guard: Pro requires explicit justification and budget >= 15%
    if resolved_category == "HIGH_RISK_DESIGN":
        if not justification or not justification.strip():
            dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
            res = DispatchResult(
                service=service,
                decision="BLOCK_AND_RESET",
                exit_code=1,
                tokens_consumed=0,
                tier="pro",
                selected_model="gemini-3.1-pro",
                hop_count=current_hop,
                duration_ms=round(dur_ms, 2),
                details="HIGH_RISK_DESIGN requires explicit justification; none provided",
                timestamp_utc=ts_iso,
                cost_usd=Decimal("0"),
                retry_count=retry_count,
            )
            _record_usage(root, res, ts)
            return res

        if ledger_path.is_file():
            cost_rep = compute_session_cost(ledger_path)
            if cost_rep.max_budget_usd > Decimal("0"):
                rem_ratio = float(cost_rep.budget_remaining_usd / cost_rep.max_budget_usd)
                if rem_ratio < MIN_PRO_BUDGET_RATIO:
                    dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
                    res = DispatchResult(
                        service=service,
                        decision="BLOCK_AND_RESET",
                        exit_code=1,
                        tokens_consumed=0,
                        tier="pro",
                        selected_model="gemini-3.1-pro",
                        hop_count=current_hop,
                        duration_ms=round(dur_ms, 2),
                        details=f"HIGH_RISK_DESIGN blocked: remaining budget ratio {rem_ratio:.1%} < {MIN_PRO_BUDGET_RATIO:.1%} threshold",
                        timestamp_utc=ts_iso,
                        cost_usd=Decimal("0"),
                        retry_count=retry_count,
                    )
                    _record_usage(root, res, ts)
                    return res

    policy = load_policy(policy_path)
    tier = policy.task_to_tier.get(resolved_category, "flash")
    requested_model = policy.tier_to_default_model.get(tier, "gemini-3.8-flash")

    route_res: RouterDecisionReport = evaluate_model_route(
        requested_model=requested_model,
        task_category=resolved_category,
        now_utc=ts,
        policy=policy,
        ledger_path=ledger_path if ledger_path.is_file() else None,
        active_session_path=session_file if session_file.is_file() else None,
        apply_reset=False,
    )

    dur_ms = (time.monotonic_ns() - t0_ns) / 1_000_000.0
    if route_res.decision == "BLOCK_AND_RESET" or route_res.exit_code != 0:
        res = DispatchResult(
            service=service,
            decision="BLOCK_AND_RESET",
            exit_code=1,
            tokens_consumed=0,
            tier=route_res.effective_tier.lower(),
            selected_model=route_res.effective_model,
            hop_count=current_hop,
            duration_ms=round(dur_ms, 2),
            details="Model router blocked dispatch: " + "; ".join(route_res.reasons),
            timestamp_utc=ts_iso,
            cost_usd=Decimal("0"),
            retry_count=retry_count,
        )
    else:
        tot_tok = estimated_input_tokens + estimated_output_tokens
        res = DispatchResult(
            service=service,
            decision="ROUTED_LLM",
            exit_code=0,
            tokens_consumed=tot_tok,
            tier=route_res.effective_tier.lower(),
            selected_model=route_res.effective_model,
            hop_count=current_hop,
            duration_ms=round(dur_ms, 2),
            details=f"Routed to {route_res.effective_model} [{route_res.effective_tier}]: " + "; ".join(route_res.reasons),
            timestamp_utc=ts_iso,
            cost_usd=Decimal("0"),
            retry_count=retry_count,
        )

    _record_usage(root, res, ts)
    return res


dispatch = dispatch_request


def _map_to_category(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ["recon", "classify", "find", "search", "extract", "parse"]):
        return "RECON"
    if any(k in low for k in ["lint", "test", "format", "check", "verify"]):
        return "LINT_TEST"
    if any(k in low for k in ["architect", "design", "security", "audit", "high_risk"]):
        return "HIGH_RISK_DESIGN"
    return "SERVICE_IMPL"


def _record_usage(repo_root: Path, res: DispatchResult, now_utc: datetime) -> None:
    """Atomically record usage to .citc/session_usage.jsonl, sync active_session.json, and attribute Dapper span cost."""
    active_span = get_current_span()
    span_ledger_file = repo_root / ".citc" / "span_cost_ledger.jsonl"
    try:
        attribute_span_cost(
            subagent_role=res.service,
            tool_name=f"dispatch:{res.decision}",
            cost_usd=res.cost_usd,
            ledger_path=span_ledger_file,
            trace_id=active_span.trace_id if active_span else None,
            span_id=active_span.span_id if active_span else None,
            parent_span_id=active_span.parent_span_id if active_span else None,
        )
    except Exception as exc:
        sys.stderr.write(f"[agent_dispatcher] Dapper span cost attribution error: {exc}\n")

    try:
        ledger_file = repo_root / ".citc" / "session_usage.jsonl"
        active_file = repo_root / ".citc" / "active_session.json"
        append_turn_usage(
            ledger_path=ledger_file,
            model=res.selected_model if res.decision == "ROUTED_LLM" else "deterministic",
            uncached_input_tokens=res.tokens_consumed if res.decision == "ROUTED_LLM" else 0,
            cached_input_tokens=0,
            output_tokens=0,
            thinking_tokens=0,
            active_session_path=active_file if active_file.is_file() else None,
            now_utc=now_utc,
        )
    except Exception as exc:
        sys.stderr.write(f"[agent_dispatcher] Usage ledger record error: {exc}\n")


def scan_services_for_unguarded_llm_calls(repo_root: Path) -> List[str]:
    """Static AST gate blocking raw unguarded LLM client calls inside services/ and production/."""
    violations: List[str] = []
    banned_prefixes = (
        "google.genai",
        "google.generativeai",
        "anthropic",
        "openai",
        "litellm",
        "langchain",
    )
    whitelisted_files = {
        "agent_dispatcher.py",
        "model_router.py",
        "session_cost.py",
        "model_pricing.py",
    }
    for scan_dir_name in ("services", "production"):
        target_dir = repo_root / scan_dir_name
        if not target_dir.is_dir():
            continue
        for py_file in sorted(target_dir.rglob("*.py")):
            if py_file.name.endswith("_test.py") or py_file.name.startswith("test_"):
                continue
            if py_file.name in whitelisted_files:
                continue
            if "__pycache__" in py_file.parts or any(p.startswith(".") for p in py_file.parts):
                continue
            try:
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            except Exception as exc:
                violations.append(f"{py_file}: Parse error: {exc}")
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        if any(a.name == p or a.name.startswith(p + ".") for p in banned_prefixes):
                            violations.append(
                                f"{py_file}:{node.lineno}: Raw LLM import '{a.name}' forbidden. Must route through base.agent_dispatcher."
                            )
                elif isinstance(node, ast.ImportFrom):
                    if node.module and any(node.module == p or node.module.startswith(p + ".") for p in banned_prefixes):
                        violations.append(
                            f"{py_file}:{node.lineno}: Raw LLM import from '{node.module}' forbidden. Must route through base.agent_dispatcher."
                        )
    return violations


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent_dispatcher",
        description="80/20 Deterministic-First Agent Dispatcher",
    )
    parser.add_argument("--service", required=True, help="Target service")
    parser.add_argument("--intent", required=True, help="Task description or query")
    parser.add_argument("--task-type", choices=["RECON", "LINT_TEST", "SERVICE_IMPL", "HIGH_RISK_DESIGN", "DETERMINISTIC", "AST", "REGEX", "SCHEMA"])
    parser.add_argument("--hops", type=int, default=1, help="Current hop count")
    parser.add_argument("--retries", type=int, default=0, help="Current retry count")
    parser.add_argument("--justification", type=str, default=None, help="Justification for HIGH_RISK_DESIGN")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")

    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    res = dispatch_request(
        service=args.service,
        intent=args.intent,
        current_hop=args.hops,
        task_type=args.task_type,
        retry_count=args.retries,
        justification=args.justification,
    )
    if args.json:
        print(json.dumps(res.to_dict(), indent=2))
    else:
        badge = "🟢 " if res.exit_code == 0 else "🚨 "
        print(f"[DISPATCHER] {badge}{res.decision} (Exit {res.exit_code}) · {res.selected_model} [{res.tier}]")
        print(f"  • {res.details}")
    return res.exit_code


if __name__ == "__main__":
    sys.exit(main())
