#!/usr/bin/env python3
"""Deterministic task cost receipt calculator for .citc/session_usage.jsonl."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Tuple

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
    if model not in MODEL_PRICING:
        raise ValueError(f"COST_UNKNOWN: unmapped model '{model}'")
    r_in, r_cache, r_out = MODEL_PRICING[model]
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
) -> str:
    """Formats the canonical 1-line [COST_RECEIPT] string."""
    try:
        cost_usd, cost_inr = compute_cost_usd_inr(in_tok, cached_tok, out_tok, model, fx_rate)
        return (
            f"[COST_RECEIPT] tokens(in={in_tok}, cached={cached_tok}, out={out_tok}) "
            f"| ${cost_usd:.4f} USD (₹{cost_inr:.2f} INR) | model={model}"
        )
    except ValueError as exc:
        return f"[COST_RECEIPT] {exc} | tokens(in={in_tok}, cached={cached_tok}, out={out_tok}) | model={model}"


def latest_session_cost_receipt(
    usage_path: Path,
    fx_rate: float = DEFAULT_FX_RATE,
) -> str:
    """Reads the latest entry from .citc/session_usage.jsonl and returns the 1-line receipt."""
    if not usage_path.is_file():
        return "[COST_RECEIPT] tokens(in=0, cached=0, out=0) | $0.0000 USD (₹0.00 INR) | model=deterministic"
    lines = [ln.strip() for ln in usage_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return "[COST_RECEIPT] tokens(in=0, cached=0, out=0) | $0.0000 USD (₹0.00 INR) | model=deterministic"
    entry: Dict[str, Any] = json.loads(lines[-1])
    uncached = int(entry.get("uncached_input_tokens", 0))
    cached = int(entry.get("cached_input_tokens", 0))
    in_tok = uncached + cached
    out_tok = int(entry.get("output_tokens", 0)) + int(entry.get("thinking_tokens", 0))
    model = str(entry.get("model", "deterministic"))
    return format_cost_receipt(in_tok=in_tok, cached_tok=cached, out_tok=out_tok, model=model, fx_rate=fx_rate)


if __name__ == "__main__":
    import sys

    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".citc/session_usage.jsonl")
    print(latest_session_cost_receipt(path))
