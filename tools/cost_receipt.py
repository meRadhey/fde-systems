#!/usr/bin/env python3
"""Deterministic task cost receipt calculator for .citc/session_usage.jsonl."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

DEFAULT_FX_RATE = 86.5

# (r_in, r_cache, r_out) per 1M tokens in USD
MODEL_PRICING: Dict[str, Tuple[float, float, float]] = {
    "deterministic": (0.0, 0.0, 0.0),
    "gemini-3.5-flash-lite": (0.075, 0.01875, 0.30),
    "gemini-3.8-flash": (0.15, 0.0375, 0.60),
    "gemini-3.1-pro-preview": (1.25, 0.3125, 5.00),
}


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


if __name__ == "__main__":
    import sys

    _repo_root = str(Path(__file__).resolve().parents[1])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".citc/session_usage.jsonl")
    print(latest_session_cost_receipt(path))
    if path.is_file():
        try:
            from production.session_cost import compute_session_cost, compute_unit_economics

            sc = compute_session_cost(path)
            slo_breaches = 1 if getattr(sc, "budget_breached", False) else 0
            tasks = _count_successful_tasks(path.parent)
            ue = compute_unit_economics(sc.cost_usd, sc.cost_inr, successful_tasks=tasks, slo_breaches=slo_breaches)
            print(
                f"[COMPLETE_SLO] status={'FAIL' if slo_breaches else 'PASS'} | "
                f"budget_remaining=${sc.budget_remaining_usd} USD | turns={sc.turns_recorded}"
            )
            print(
                f"[UNIT_ECONOMICS] cumulative=${sc.cost_usd} USD (₹{sc.cost_inr} INR) | "
                f"tasks={tasks} | cost_per_successful_task=${ue.cost_per_successful_task_usd} USD "
                f"(₹{ue.cost_per_successful_task_inr} INR) | status={ue.efficiency_status}"
            )
        except Exception as exc:
            print(f"[COST_RECEIPT] ⚠️ SLO/Unit Economics skipped: {exc}", file=sys.stderr)
