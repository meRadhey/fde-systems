#!/usr/bin/env python3
"""Deterministic task cost receipt calculator for .citc/session_usage.jsonl."""

from __future__ import annotations

import argparse
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError

DEFAULT_FX_RATE = 86.5
_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]

# (r_in, r_cache, r_out) per 1M tokens in USD
MODEL_PRICING: Dict[str, Tuple[float, float, float]] = {
    "deterministic": (0.0, 0.0, 0.0),
    "gemini-3.5-flash-lite": (0.075, 0.01875, 0.30),
    "gemini-3.8-flash": (0.15, 0.0375, 0.60),
    "gemini-3.1-pro-preview": (1.25, 0.3125, 5.00),
}


class UnitEconomicsReceipt(BaseModel):
    """Strict Pydantic V2 unit economics payload."""

    model_config = ConfigDict(extra="forbid")

    cumulative_cost_usd: float = Field(..., ge=0.0)
    cumulative_cost_inr: float = Field(..., ge=0.0)
    successful_tasks: int = Field(..., ge=1)
    failed_tasks: int = Field(default=0, ge=0)
    slo_breaches: int = Field(default=0, ge=0)
    cost_per_successful_task_usd: float = Field(..., ge=0.0)
    cost_per_successful_task_inr: float = Field(..., ge=0.0)
    efficiency_status: Literal["HEALTHY", "WASTEFUL", "NO_SUCCESSFUL_TASKS"]


class CostReceiptV2(BaseModel):
    """Strict Pydantic V2 Stop-hook cost and unit economics receipt."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0"] = "2.0"
    status: Literal["PASS", "FAIL"]
    model: str = Field(..., min_length=1)
    input_tokens: int = Field(..., ge=0)
    cached_tokens: int = Field(..., ge=0)
    output_tokens: int = Field(..., ge=0)
    cost_usd: float = Field(..., ge=0.0)
    cost_inr: float = Field(..., ge=0.0)
    budget_remaining_usd: float
    budget_breached: bool
    integrity_verified: bool = True
    turns_recorded: int = Field(..., ge=0)
    latency_ms: Optional[float] = Field(default=None, ge=0.0)
    unit_economics: UnitEconomicsReceipt


def _ensure_repo_on_sys_path() -> None:
    repo_root = str(_DEFAULT_REPO_ROOT)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)


def compute_cost_usd_inr(
    in_tok: int,
    cached_tok: int,
    out_tok: int,
    model: str,
    fx_rate: float = DEFAULT_FX_RATE,
) -> Tuple[float, float]:
    """Computes exact USD and INR cost; raises ValueError('COST_UNKNOWN: ...') on unmapped model."""
    if model in MODEL_PRICING:
        r_in, r_cache, r_out = MODEL_PRICING[model]
    else:
        from production.session_cost import MODEL_PRICING_CATALOG, resolve_model_tier

        tier = resolve_model_tier(model)
        if tier is None or tier not in MODEL_PRICING_CATALOG:
            raise ValueError(f"COST_UNKNOWN: unmapped model '{model}'")
        d_in, d_cache, d_out, _, _, _ = MODEL_PRICING_CATALOG[tier]
        r_in, r_cache, r_out = float(d_in), float(d_cache), float(d_out)
    uncached_in = max(0, in_tok - cached_tok)
    cost_usd = (uncached_in / 1e6 * r_in) + (cached_tok / 1e6 * r_cache) + (out_tok / 1e6 * r_out)
    cost_inr = cost_usd * fx_rate
    return cost_usd, cost_inr


def format_cost_receipt(
    in_tok: int,
    cached_tok: int,
    out_tok: int,
    model: str,
    fx_rate: float = DEFAULT_FX_RATE,
    latency_ms: Optional[float] = None,
) -> str:
    """Formats the canonical 1-line [COST_RECEIPT] string."""
    latency_suffix = f" | latency={latency_ms:.1f}ms" if latency_ms is not None else ""
    try:
        cost_usd, cost_inr = compute_cost_usd_inr(in_tok, cached_tok, out_tok, model, fx_rate)
        return (
            f"[COST_RECEIPT] tokens(in={in_tok}, cached={cached_tok}, out={out_tok}) "
            f"| ${cost_usd:.4f} USD (₹{cost_inr:.2f} INR) | model={model}{latency_suffix}"
        )
    except ValueError as exc:
        return (
            f"[COST_RECEIPT] {exc} | tokens(in={in_tok}, cached={cached_tok}, out={out_tok}) "
            f"| model={model}{latency_suffix}"
        )


def latest_session_cost_receipt(
    usage_path: Path,
    fx_rate: float = DEFAULT_FX_RATE,
    latency_ms: Optional[float] = None,
) -> str:
    """Reads the latest entry from .citc/session_usage.jsonl and returns the 1-line receipt."""
    latency_suffix = f" | latency={latency_ms:.1f}ms" if latency_ms is not None else ""
    if not usage_path.is_file():
        return f"[COST_RECEIPT] tokens(in=0, cached=0, out=0) | $0.0000 USD (₹0.00 INR) | model=deterministic{latency_suffix}"
    lines = [ln.strip() for ln in usage_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return f"[COST_RECEIPT] tokens(in=0, cached=0, out=0) | $0.0000 USD (₹0.00 INR) | model=deterministic{latency_suffix}"
    entry: Dict[str, Any] = json.loads(lines[-1])
    # Fallback to the latest non-zero token entry if the trailing entry is a 0-token deterministic ping
    if (
        int(entry.get("uncached_input_tokens", 0)) == 0
        and int(entry.get("cached_input_tokens", 0)) == 0
        and int(entry.get("output_tokens", 0)) == 0
        and int(entry.get("thinking_tokens", 0)) == 0
    ):
        for raw_ln in reversed(lines[:-1]):
            cand = json.loads(raw_ln)
            if (
                int(cand.get("uncached_input_tokens", 0)) > 0
                or int(cand.get("cached_input_tokens", 0)) > 0
                or int(cand.get("output_tokens", 0)) > 0
                or int(cand.get("thinking_tokens", 0)) > 0
            ):
                entry = cand
                break
    uncached = int(entry.get("uncached_input_tokens", 0))
    cached = int(entry.get("cached_input_tokens", 0))
    in_tok = uncached + cached
    out_tok = int(entry.get("output_tokens", 0)) + int(entry.get("thinking_tokens", 0))
    model = str(entry.get("model", "deterministic"))
    resolved_latency = latency_ms if latency_ms is not None else (
        float(entry["latency_ms"]) if entry.get("latency_ms") is not None else None
    )
    return format_cost_receipt(
        in_tok=in_tok,
        cached_tok=cached,
        out_tok=out_tok,
        model=model,
        fx_rate=fx_rate,
        latency_ms=resolved_latency,
    )


def _count_successful_tasks(citc_dir: Path) -> int:
    """Counts SUBMITTED CLs in .citc/cl_*.json (minimum 1) as unit-economics denominator."""
    if not citc_dir.is_dir():
        return 1
    count = 0
    for p in citc_dir.glob("cl_*.json"):
        try:
            if json.loads(p.read_text(encoding="utf-8")).get("status") == "SUBMITTED":
                count += 1
        except Exception:
            continue
    return max(1, count)


def _extract_latest_turn_metrics(
    usage_path: Path,
    latency_ms: Optional[float] = None,
) -> Tuple[int, int, int, str, Optional[float]]:
    """Extracts and validates latest non-zero turn metrics from session_usage.jsonl."""
    if not usage_path.is_file():
        return 0, 0, 0, "deterministic", latency_ms
    lines = [ln.strip() for ln in usage_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return 0, 0, 0, "deterministic", latency_ms

    parsed_entries: List[Dict[str, Any]] = []
    for raw_ln in lines:
        parsed = json.loads(raw_ln)
        if not isinstance(parsed, dict):
            raise ValueError("CORRUPT_USAGE_JSONL: line is not a JSON object")
        parsed_entries.append(parsed)

    entry = parsed_entries[-1]
    if (
        int(entry.get("uncached_input_tokens", 0)) == 0
        and int(entry.get("cached_input_tokens", 0)) == 0
        and int(entry.get("output_tokens", 0)) == 0
        and int(entry.get("thinking_tokens", 0)) == 0
    ):
        for cand in reversed(parsed_entries[:-1]):
            if (
                int(cand.get("uncached_input_tokens", 0)) > 0
                or int(cand.get("cached_input_tokens", 0)) > 0
                or int(cand.get("output_tokens", 0)) > 0
                or int(cand.get("thinking_tokens", 0)) > 0
            ):
                entry = cand
                break

    uncached = int(entry.get("uncached_input_tokens", 0))
    cached = int(entry.get("cached_input_tokens", 0))
    out_tok = int(entry.get("output_tokens", 0)) + int(entry.get("thinking_tokens", 0))
    if uncached < 0 or cached < 0 or out_tok < 0:
        raise ValueError("NEGATIVE_TOKEN_COUNT")
    in_tok = uncached + cached
    model = str(entry.get("model", "deterministic"))
    resolved_latency = latency_ms if latency_ms is not None else (
        float(entry["latency_ms"]) if entry.get("latency_ms") is not None else None
    )
    return in_tok, cached, out_tok, model, resolved_latency


def build_cost_receipt_v2(
    usage_path: Path,
    fx_rate: float = DEFAULT_FX_RATE,
    latency_ms: Optional[float] = None,
) -> Tuple[CostReceiptV2, str, str, str]:
    """Builds and strictly validates CostReceiptV2 and human-readable telemetry lines."""
    _ensure_repo_on_sys_path()
    from production.session_cost import compute_session_cost, compute_unit_economics

    in_tok, cached, out_tok, model, resolved_latency = _extract_latest_turn_metrics(
        usage_path, latency_ms=latency_ms
    )
    # Validates model pricing mapping (raises ValueError('COST_UNKNOWN: ...') on unmapped model)
    compute_cost_usd_inr(in_tok, cached, out_tok, model, fx_rate)
    cost_line = format_cost_receipt(
        in_tok=in_tok,
        cached_tok=cached,
        out_tok=out_tok,
        model=model,
        fx_rate=fx_rate,
        latency_ms=resolved_latency,
    )

    sc = compute_session_cost(usage_path, usd_to_inr_rate=Decimal(str(fx_rate)))
    if not sc.integrity_verified or sc.exit_code == 2:
        raise ValueError(f"LEDGER_INTEGRITY_BREACH: exit_code={sc.exit_code}")
    if getattr(sc, "budget_breached", False) or sc.exit_code == 1:
        raise ValueError(
            f"BUDGET_BREACHED: cost_usd={sc.cost_usd} > max_budget_usd={sc.max_budget_usd}"
        )

    tasks = _count_successful_tasks(usage_path.parent)
    ue = compute_unit_economics(
        sc.cost_usd,
        sc.cost_inr,
        successful_tasks=tasks,
        slo_breaches=0,
    )
    if ue.efficiency_status != "HEALTHY":
        raise ValueError(f"UNIT_ECONOMICS_BREACH: status={ue.efficiency_status}")

    ue_receipt = UnitEconomicsReceipt.model_validate(
        {
            "cumulative_cost_usd": float(sc.cost_usd),
            "cumulative_cost_inr": float(sc.cost_inr),
            "successful_tasks": ue.successful_tasks,
            "failed_tasks": ue.failed_tasks,
            "slo_breaches": ue.slo_breaches,
            "cost_per_successful_task_usd": float(ue.cost_per_successful_task_usd),
            "cost_per_successful_task_inr": float(ue.cost_per_successful_task_inr),
            "efficiency_status": ue.efficiency_status,
        }
    )
    receipt = CostReceiptV2.model_validate(
        {
            "schema_version": "2.0",
            "status": "PASS",
            "model": model,
            "input_tokens": in_tok,
            "cached_tokens": cached,
            "output_tokens": out_tok,
            "cost_usd": float(sc.cost_usd),
            "cost_inr": float(sc.cost_inr),
            "budget_remaining_usd": float(sc.budget_remaining_usd),
            "budget_breached": bool(sc.budget_breached),
            "integrity_verified": bool(sc.integrity_verified),
            "turns_recorded": int(sc.turns_recorded),
            "latency_ms": resolved_latency,
            "unit_economics": ue_receipt.model_dump(),
        }
    )
    slo_line = (
        f"[COMPLETE_SLO] status=PASS | "
        f"budget_remaining=${sc.budget_remaining_usd} USD | turns={sc.turns_recorded}"
    )
    ue_line = (
        f"[UNIT_ECONOMICS] cumulative=${sc.cost_usd} USD (₹{sc.cost_inr} INR) | "
        f"tasks={tasks} | cost_per_successful_task=${ue.cost_per_successful_task_usd} USD "
        f"(₹{ue.cost_per_successful_task_inr} INR) | status={ue.efficiency_status}"
    )
    return receipt, cost_line, slo_line, ue_line


def trigger_headless_healer(
    reason: str,
    repo_root: Optional[Path] = None,
) -> bool:
    """Spawns non-blocking production/headless_healer.py on Exit-1 breach with recursion guard."""
    if os.environ.get("_HEADLESS_HEAL_ACTIVE") == "1" or os.environ.get("FDE_DISABLE_AUTO_HEAL") == "1":
        return False
    root = (repo_root or _DEFAULT_REPO_ROOT).resolve()
    cb_path = root / ".citc" / "healer_circuit_breaker.json"
    if cb_path.is_file():
        try:
            cb_data = json.loads(cb_path.read_text(encoding="utf-8"))
            if cb_data.get("state") == "QUARANTINED":
                sys.stderr.write("[COST_RECEIPT] Healer circuit breaker QUARANTINED; skipping auto-heal.\n")
                return False
        except (OSError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"[COST_RECEIPT] Circuit breaker read warning: {exc}\n")

    healer_script = root / "production" / "headless_healer.py"
    if not healer_script.is_file():
        sys.stderr.write(f"[COST_RECEIPT] headless_healer.py missing at {healer_script}; skip trigger.\n")
        return False

    env = os.environ.copy()
    env["_HEADLESS_HEAL_ACTIVE"] = "1"
    env["COST_RECEIPT_BREACH_REASON"] = reason[:500]
    env["PYTHONPATH"] = f"{root}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
    try:
        subprocess.Popen(
            [
                sys.executable,
                str(healer_script),
                "--auto-worktree",
                "--repo-root",
                str(root),
                "--max-steps",
                "2",
                "--json",
            ],
            cwd=str(root),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except OSError as exc:
        sys.stderr.write(f"[COST_RECEIPT] Failed spawning headless_healer ({reason}): {exc}\n")
        return False


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Strict Pydantic V2 Cost & Unit Economics Stop Hook.")
    parser.add_argument("usage_path", nargs="?", default=".citc/session_usage.jsonl", help="Path to session_usage.jsonl")
    parser.add_argument("--json", action="store_true", help="Emit pure deterministic CostReceiptV2 JSON to stdout")
    parser.add_argument("--repo-root", type=str, default=None, help="Repository root for headless_healer trigger")
    args = parser.parse_args(argv)

    usage_path = Path(args.usage_path)
    repo_root = Path(args.repo_root).resolve() if args.repo_root else _DEFAULT_REPO_ROOT

    try:
        receipt, cost_line, slo_line, ue_line = build_cost_receipt_v2(usage_path)
    except (ValidationError, ValueError, json.JSONDecodeError, OSError, TypeError) as exc:
        triggered = trigger_headless_healer(reason=str(exc), repo_root=repo_root)
        sys.stderr.write(f"[COST_RECEIPT_BREACH] reason={exc} | headless_healer_triggered={triggered}\n")
        return 1

    payload = receipt.model_dump(mode="json")
    if args.json:
        print(json.dumps(payload, sort_keys=True, indent=2))
    else:
        compact_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        print(cost_line)
        print(slo_line)
        print(ue_line)
        print(f"[UNIT_ECONOMICS_JSON] {compact_json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
