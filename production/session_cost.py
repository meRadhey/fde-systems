#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Canonical SRE & FinOps GenAI Session Cost Engine.

Enforces exact, deterministic per-turn token and monetary cost accounting over
an append-only JSONL turn ledger (.citc/session_usage.jsonl).

Key Architectural Invariants:
1. Multi-Token Separation: Separates uncached_input, cached_input, output, and
   thinking tokens.
2. Exact Decimal Math: Uses decimal.Decimal for all currency and rate operations
   to eliminate IEEE 754 floating point drift.
3. Long-Context Tier Switching: Automatically switches to 200k+ token tier pricing
   when prompt input exceeds 200,000 tokens per turn.
4. Avogadro Telemetry Mol: Defines compute_mol explicitly as:
   1 mol = 1,000,000 normalized compute-weighted tokens
   compute_tokens = uncached_in + 0.25 * cached_in + 4.0 * (output + thinking)
5. Tamper-Evident SHA-256 Hash Chain: Enforces append-only cryptographic monotonicity.

Exit Code Contract:
    0: Valid ledger & pricing config, cost computed and within budget cap.
    1: Monetary or token budget cap breached (cost_usd > max_budget_usd), or tampered hash chain.
    2: Missing/corrupt usage ledger, unknown model ID, or negative/invalid token counts.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

LONG_CONTEXT_THRESHOLD = 200_000
DEFAULT_MAX_BUDGET_USD = Decimal("2.00")
DEFAULT_USD_TO_INR = Decimal("86.50")

# Standard Google Gemini API Pricing Catalog (USD per 1,000,000 tokens)
# (uncached_input_normal, cached_input_normal, output_normal,
#  uncached_input_long,   cached_input_long,   output_long)
MODEL_PRICING_CATALOG: Dict[str, Tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]] = {
    # Gemini 3.8 / 2.5 / 2.0 Flash (Hydrogen / Flash Tier)
    "flash": (
        Decimal("0.075"),
        Decimal("0.01875"),
        Decimal("0.30"),
        Decimal("0.15"),
        Decimal("0.0375"),
        Decimal("0.60"),
    ),
    # Gemini 3.5 / 2.5 Flash-Lite (Cheapest Execution Tier)
    "flash-lite": (
        Decimal("0.075"),
        Decimal("0.01875"),
        Decimal("0.30"),
        Decimal("0.15"),
        Decimal("0.0375"),
        Decimal("0.60"),
    ),
    # Gemini 3.1 / 2.5 Pro (Deep Architecture & Reasoning Tier)
    "pro": (
        Decimal("1.25"),
        Decimal("0.3125"),
        Decimal("5.00"),
        Decimal("2.50"),
        Decimal("0.625"),
        Decimal("10.00"),
    ),
    # Deterministic / Zero-Token Tier
    "deterministic": (
        Decimal("0"),
        Decimal("0"),
        Decimal("0"),
        Decimal("0"),
        Decimal("0"),
        Decimal("0"),
    ),
}

MODEL_PATTERNS = [
    (("lite", "flash-lite", "flash_lite"), "flash-lite"),
    (("pro", "carbon", "argon"), "pro"),
    (("deterministic", "0_token"), "deterministic"),
    (("flash", "hydrogen"), "flash"),
]


def resolve_model_tier(model_id: str) -> Optional[str]:
    """Resolves a canonical model pricing tier from model identifier."""
    if not model_id:
        return None
    clean = model_id.strip().lower()
    if clean in ("none", "null"):
        return "deterministic"
    for patterns, tier in MODEL_PATTERNS:
        if any(p in clean for p in patterns):
            return tier
    if clean in MODEL_PRICING_CATALOG:
        return clean
    return None


@dataclass(frozen=True)
class TurnUsageEntry:
    turn_index: int
    model: str
    uncached_input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    thinking_tokens: int
    timestamp_utc: str
    prev_hash: str
    hash: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "turn_index": self.turn_index,
            "model": self.model,
            "uncached_input_tokens": self.uncached_input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "output_tokens": self.output_tokens,
            "thinking_tokens": self.thinking_tokens,
            "timestamp_utc": self.timestamp_utc,
            "prev_hash": self.prev_hash,
            "hash": self.hash,
        }


@dataclass(frozen=True)
class SessionCostReport:
    total_uncached_input_tokens: int
    total_cached_input_tokens: int
    total_output_tokens: int
    total_thinking_tokens: int
    cumulative_tokens: int
    compute_weighted_tokens: Decimal
    compute_mol: Decimal
    raw_mol: Decimal
    cost_usd: Decimal
    cost_inr: Decimal
    max_budget_usd: Decimal
    budget_remaining_usd: Decimal
    budget_breached: bool
    turns_recorded: int
    models_used: List[str]
    integrity_verified: bool
    exit_code: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_uncached_input_tokens": self.total_uncached_input_tokens,
            "total_cached_input_tokens": self.total_cached_input_tokens,
            "total_output_tokens": self.total_output_tokens,
            "total_thinking_tokens": self.total_thinking_tokens,
            "cumulative_tokens": self.cumulative_tokens,
            "compute_weighted_tokens": str(self.compute_weighted_tokens),
            "compute_mol": str(self.compute_mol),
            "raw_mol": str(self.raw_mol),
            "cost_usd": str(self.cost_usd),
            "cost_inr": str(self.cost_inr),
            "max_budget_usd": str(self.max_budget_usd),
            "budget_remaining_usd": str(self.budget_remaining_usd),
            "budget_breached": self.budget_breached,
            "turns_recorded": self.turns_recorded,
            "models_used": self.models_used,
            "integrity_verified": self.integrity_verified,
            "exit_code": self.exit_code,
        }


def compute_turn_hash(payload_without_hash: Dict[str, Any]) -> str:
    """Computes deterministic SHA-256 digest of turn usage metadata."""
    canonical = json.dumps(payload_without_hash, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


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


def _acquire_ledger_lock(ledger_path: Path):
    """Context-like helper returning an open locked handle for serialized ledger writes."""
    import contextlib

    @contextlib.contextmanager
    def _ctx():
        lock_file = Path(f"{ledger_path}.lock")
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_file, "a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    return _ctx()


def record_turn_usage(
    ledger_path: Path,
    model: str,
    uncached_input_tokens: int,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
    thinking_tokens: int = 0,
    now_utc: Optional[datetime] = None,
    **kwargs: Any,
) -> TurnUsageEntry:
    """Appends a turn to the session usage ledger with POSIX flock & monotonic hash chaining."""
    if uncached_input_tokens < 0 or cached_input_tokens < 0 or output_tokens < 0 or thinking_tokens < 0:
        raise ValueError("Negative token counts are strictly forbidden")

    tier = resolve_model_tier(model)
    if tier is None:
        raise ValueError(f"Unknown model identifier '{model}' cannot be priced")

    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    ledger_path.parent.mkdir(parents=True, exist_ok=True)

    with _acquire_ledger_lock(ledger_path):
        prev_hash = "0" * 64
        next_index = 1
        if ledger_path.is_file() and ledger_path.stat().st_size > 0:
            with open(ledger_path, "r", encoding="utf-8") as f:
                lines = [ln.strip() for ln in f if ln.strip()]
            if lines:
                last_entry = json.loads(lines[-1])
                prev_hash = last_entry.get("hash", "0" * 64)
                next_index = int(last_entry.get("turn_index", 0)) + 1

        payload: Dict[str, Any] = {
            "turn_index": next_index,
            "model": model,
            "uncached_input_tokens": int(uncached_input_tokens),
            "cached_input_tokens": int(cached_input_tokens),
            "output_tokens": int(output_tokens),
            "thinking_tokens": int(thinking_tokens),
            "timestamp_utc": now_utc.isoformat(),
            "prev_hash": prev_hash,
        }
        cur_hash = compute_turn_hash(payload)
        payload["hash"] = cur_hash

        entry = TurnUsageEntry(
            turn_index=next_index,
            model=model,
            uncached_input_tokens=uncached_input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=output_tokens,
            thinking_tokens=thinking_tokens,
            timestamp_utc=payload["timestamp_utc"],
            prev_hash=prev_hash,
            hash=cur_hash,
        )

        with open(ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload) + chr(10))
            f.flush()
            os.fsync(f.fileno())

        return entry


def repair_session_ledger(ledger_path: Path) -> Tuple[bool, str]:
    """Re-chains monotonic turn_index and SHA-256 hashes atomically under POSIX flock."""
    if not ledger_path.is_file():
        return True, "Ledger does not exist; nothing to repair."

    with _acquire_ledger_lock(ledger_path):
        with open(ledger_path, "r", encoding="utf-8") as f:
            raw_lines = [ln.strip() for ln in f if ln.strip()]

        repaired_lines: List[str] = []
        prev_hash = "0" * 64
        for idx, raw in enumerate(raw_lines, start=1):
            entry = json.loads(raw)
            payload = {
                "turn_index": idx,
                "model": entry.get("model", "deterministic"),
                "uncached_input_tokens": int(entry.get("uncached_input_tokens", 0)),
                "cached_input_tokens": int(entry.get("cached_input_tokens", 0)),
                "output_tokens": int(entry.get("output_tokens", 0)),
                "thinking_tokens": int(entry.get("thinking_tokens", 0)),
                "timestamp_utc": entry.get("timestamp_utc") or datetime.now(timezone.utc).isoformat(),
                "prev_hash": prev_hash,
            }
            cur_hash = compute_turn_hash(payload)
            payload["hash"] = cur_hash
            repaired_lines.append(json.dumps(payload))
            prev_hash = cur_hash

        with tempfile.NamedTemporaryFile(
            "w", dir=ledger_path.parent, delete=False, encoding="utf-8"
        ) as tf:
            for ln in repaired_lines:
                tf.write(ln + "\n")
            tf.flush()
            os.fsync(tf.fileno())
            tmp_name = tf.name
        os.replace(tmp_name, ledger_path)
        return True, f"Repaired {len(repaired_lines)} turns in {ledger_path}"


def append_turn_usage(
    ledger_path: Path,
    model: str,
    uncached_input_tokens: int,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
    thinking_tokens: int = 0,
    active_session_path: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
    max_budget_usd: Decimal = DEFAULT_MAX_BUDGET_USD,
) -> Tuple[int, Optional[TurnUsageEntry], SessionCostReport]:
    """Atomically appends turn to usage ledger, syncs active_session.json, and enforces limits.

    Returns:
        (exit_code, TurnUsageEntry, SessionCostReport)
        exit_code 0: Compliant append within budget and context limits.
        exit_code 1: Context bloat (cumulative_tokens >= 200,000), turns >= 18, or budget exhausted.
        exit_code 2: Corrupt JSON, negative tokens, unknown model, or I/O failure.
    """
    ts = now_utc or datetime.now(timezone.utc)
    if not isinstance(ts, datetime) or ts.tzinfo is None:
        rep = compute_session_cost(ledger_path, max_budget_usd=max_budget_usd)
        return 2, None, rep

    if (
        uncached_input_tokens < 0
        or cached_input_tokens < 0
        or output_tokens < 0
        or thinking_tokens < 0
    ):
        rep = compute_session_cost(ledger_path, max_budget_usd=max_budget_usd)
        return 2, None, rep

    tier = resolve_model_tier(model)
    if tier is None:
        rep = compute_session_cost(ledger_path, max_budget_usd=max_budget_usd)
        return 2, None, rep

    try:
        entry = record_turn_usage(
            ledger_path=ledger_path,
            model=model,
            uncached_input_tokens=uncached_input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=output_tokens,
            thinking_tokens=thinking_tokens,
            now_utc=ts,
        )
    except Exception:
        rep = compute_session_cost(ledger_path, max_budget_usd=max_budget_usd)
        return 2, None, rep

    report = compute_session_cost(ledger_path, max_budget_usd=max_budget_usd)

    target_session_file = active_session_path
    if target_session_file is None:
        cand = ledger_path.parent / "active_session.json"
        if cand.is_file():
            target_session_file = cand

    if target_session_file and target_session_file.is_file():
        try:
            with open(target_session_file, "r", encoding="utf-8") as f:
                sess_data = json.load(f)
            sess_data["cumulative_tokens"] = report.cumulative_tokens
            sess_data["cost_usd"] = float(report.cost_usd)
            sess_data["cost_inr"] = float(report.cost_inr)
            sess_data["compute_mol"] = float(report.compute_mol)
            sess_data["budget_remaining_usd"] = float(report.budget_remaining_usd)
            sess_data["updated_at_utc"] = ts.isoformat()
            atomic_write_json(target_session_file, sess_data)
        except Exception:
            return 2, entry, report

    if report.exit_code == 2:
        return 2, entry, report

    if (
        report.cumulative_tokens >= LONG_CONTEXT_THRESHOLD
        or report.turns_recorded >= 18
        or report.budget_remaining_usd <= Decimal("0")
        or report.budget_breached
    ):
        return 1, entry, report

    return 0, entry, report


def audit_ledger_integrity(ledger_path: Path) -> Tuple[int, str]:
    """Audits cryptographic hash chain and monotonic turn index validity.

    Returns:
        (0, "...") on valid ledger.
        (1, "...") on tampered payload or broken hash chain / non-monotonic index.
        (2, "...") on corrupt JSON or I/O failure.
    """
    if not ledger_path.is_file():
        return 0, "Ledger does not exist yet (clean start)"

    try:
        with open(ledger_path, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
    except (OSError, IOError) as exc:
        return 2, f"I/O error reading ledger: {exc}"

    expected_prev = "0" * 64
    for idx, raw in enumerate(lines, start=1):
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError as exc:
            return 2, f"Line {idx} corrupted JSON: {exc}"

        turn_idx = entry.get("turn_index")
        if turn_idx != idx:
            return 1, f"Non-monotonic turn index at line {idx}: found {turn_idx}, expected {idx}"

        prev_hash = entry.get("prev_hash")
        if prev_hash != expected_prev:
            return 1, f"Hash chain broken at turn {idx}: prev_hash {prev_hash} != {expected_prev}"

        claimed_hash = entry.get("hash")
        payload = {k: v for k, v in entry.items() if k != "hash"}
        actual_hash = compute_turn_hash(payload)
        if claimed_hash != actual_hash:
            return 1, f"Tampered payload at turn {idx}: hash {claimed_hash} != {actual_hash}"

        expected_prev = claimed_hash

    return 0, f"Verified {len(lines)} turns in hash chain"


def compute_session_cost(
    ledger_path: Path,
    max_budget_usd: Decimal = DEFAULT_MAX_BUDGET_USD,
    usd_to_inr_rate: Decimal = DEFAULT_USD_TO_INR,
    custom_pricing: Optional[Dict[str, Tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]]] = None,
) -> SessionCostReport:
    """Computes deterministic session cost over append-only ledger (.citc/session_usage.jsonl)."""
    catalog = dict(MODEL_PRICING_CATALOG)
    if custom_pricing:
        catalog.update(custom_pricing)

    if not ledger_path.is_file():
        # Clean empty session ledger
        return SessionCostReport(
            total_uncached_input_tokens=0,
            total_cached_input_tokens=0,
            total_output_tokens=0,
            total_thinking_tokens=0,
            cumulative_tokens=0,
            compute_weighted_tokens=Decimal("0"),
            compute_mol=Decimal("0.0000"),
            raw_mol=Decimal("0.0000"),
            cost_usd=Decimal("0.000000"),
            cost_inr=Decimal("0.00"),
            max_budget_usd=max_budget_usd,
            budget_remaining_usd=max_budget_usd,
            budget_breached=False,
            turns_recorded=0,
            models_used=[],
            integrity_verified=True,
            exit_code=0,
        )

    # 1. Audit hash chain integrity
    integrity_code, integrity_reason = audit_ledger_integrity(ledger_path)
    if integrity_code != 0:
        return SessionCostReport(
            total_uncached_input_tokens=0,
            total_cached_input_tokens=0,
            total_output_tokens=0,
            total_thinking_tokens=0,
            cumulative_tokens=0,
            compute_weighted_tokens=Decimal("0"),
            compute_mol=Decimal("0.0000"),
            raw_mol=Decimal("0.0000"),
            cost_usd=Decimal("0.000000"),
            cost_inr=Decimal("0.00"),
            max_budget_usd=max_budget_usd,
            budget_remaining_usd=max_budget_usd,
            budget_breached=(integrity_code == 1),
            turns_recorded=0,
            models_used=[],
            integrity_verified=False,
            exit_code=integrity_code,
        )

    # 2. Accumulate tokens and calculate cost per turn
    total_uncached_in = 0
    total_cached_in = 0
    total_out = 0
    total_thinking = 0
    total_cost_usd = Decimal("0")
    total_compute_tokens = Decimal("0")
    models_used: List[str] = []

    try:
        with open(ledger_path, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
    except Exception:
        return SessionCostReport(
            total_uncached_input_tokens=0,
            total_cached_input_tokens=0,
            total_output_tokens=0,
            total_thinking_tokens=0,
            cumulative_tokens=0,
            compute_weighted_tokens=Decimal("0"),
            compute_mol=Decimal("0.0000"),
            raw_mol=Decimal("0.0000"),
            cost_usd=Decimal("0.000000"),
            cost_inr=Decimal("0.00"),
            max_budget_usd=max_budget_usd,
            budget_remaining_usd=max_budget_usd,
            budget_breached=False,
            turns_recorded=0,
            models_used=[],
            integrity_verified=False,
            exit_code=2,
        )

    for idx, raw in enumerate(lines, start=1):
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            return SessionCostReport(
                total_uncached_input_tokens=0,
                total_cached_input_tokens=0,
                total_output_tokens=0,
                total_thinking_tokens=0,
                cumulative_tokens=0,
                compute_weighted_tokens=Decimal("0"),
                compute_mol=Decimal("0.0000"),
                raw_mol=Decimal("0.0000"),
                cost_usd=Decimal("0.000000"),
                cost_inr=Decimal("0.00"),
                max_budget_usd=max_budget_usd,
                budget_remaining_usd=max_budget_usd,
                budget_breached=False,
                turns_recorded=0,
                models_used=[],
                integrity_verified=False,
                exit_code=2,
            )

        u_in = int(entry.get("uncached_input_tokens", 0))
        c_in = int(entry.get("cached_input_tokens", 0))
        out = int(entry.get("output_tokens", 0))
        th = int(entry.get("thinking_tokens", 0))
        model_id = str(entry.get("model", ""))

        if u_in < 0 or c_in < 0 or out < 0 or th < 0:
            return SessionCostReport(
                total_uncached_input_tokens=0,
                total_cached_input_tokens=0,
                total_output_tokens=0,
                total_thinking_tokens=0,
                cumulative_tokens=0,
                compute_weighted_tokens=Decimal("0"),
                compute_mol=Decimal("0.0000"),
                raw_mol=Decimal("0.0000"),
                cost_usd=Decimal("0.000000"),
                cost_inr=Decimal("0.00"),
                max_budget_usd=max_budget_usd,
                budget_remaining_usd=max_budget_usd,
                budget_breached=False,
                turns_recorded=0,
                models_used=[],
                integrity_verified=False,
                exit_code=2,
            )

        tier = resolve_model_tier(model_id)
        if not tier or tier not in catalog:
            return SessionCostReport(
                total_uncached_input_tokens=0,
                total_cached_input_tokens=0,
                total_output_tokens=0,
                total_thinking_tokens=0,
                cumulative_tokens=0,
                compute_weighted_tokens=Decimal("0"),
                compute_mol=Decimal("0.0000"),
                raw_mol=Decimal("0.0000"),
                cost_usd=Decimal("0.000000"),
                cost_inr=Decimal("0.00"),
                max_budget_usd=max_budget_usd,
                budget_remaining_usd=max_budget_usd,
                budget_breached=False,
                turns_recorded=0,
                models_used=[],
                integrity_verified=False,
                exit_code=2,
            )

        if model_id not in models_used:
            models_used.append(model_id)

        rates = catalog[tier]
        total_prompt_in = u_in + c_in
        is_long_context = total_prompt_in > LONG_CONTEXT_THRESHOLD

        if is_long_context:
            r_in, r_cache, r_out = rates[3], rates[4], rates[5]
        else:
            r_in, r_cache, r_out = rates[0], rates[1], rates[2]

        one_million = Decimal("1000000")
        turn_cost = (
            (Decimal(u_in) * r_in) +
            (Decimal(c_in) * r_cache) +
            ((Decimal(out) + Decimal(th)) * r_out)
        ) / one_million

        # Compute-weighted token math:
        # 1.0 * uncached_in + 0.25 * cached_in + 4.0 * (output + thinking)
        compute_tokens = (
            Decimal(u_in) +
            (Decimal("0.25") * Decimal(c_in)) +
            (Decimal("4.0") * (Decimal(out) + Decimal(th)))
        )

        total_uncached_in += u_in
        total_cached_in += c_in
        total_out += out
        total_thinking += th
        total_cost_usd += turn_cost
        total_compute_tokens += compute_tokens

    cum_tokens = total_uncached_in + total_cached_in + total_out + total_thinking
    compute_mol = (total_compute_tokens / Decimal("1000000")).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    raw_mol = (Decimal(cum_tokens) / Decimal("1000000")).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    cost_usd_quantized = total_cost_usd.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    cost_inr = (cost_usd_quantized * usd_to_inr_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    remaining_budget = max_budget_usd - cost_usd_quantized
    breached = cost_usd_quantized > max_budget_usd
    exit_code = 1 if breached else 0

    return SessionCostReport(
        total_uncached_input_tokens=total_uncached_in,
        total_cached_input_tokens=total_cached_in,
        total_output_tokens=total_out,
        total_thinking_tokens=total_thinking,
        cumulative_tokens=cum_tokens,
        compute_weighted_tokens=total_compute_tokens,
        compute_mol=compute_mol,
        raw_mol=raw_mol,
        cost_usd=cost_usd_quantized,
        cost_inr=cost_inr,
        max_budget_usd=max_budget_usd,
        budget_remaining_usd=remaining_budget,
        budget_breached=breached,
        turns_recorded=len(lines),
        models_used=models_used,
        integrity_verified=True,
        exit_code=exit_code,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="session_cost",
        description="Canonical SRE & FinOps GenAI Session Cost Engine",
    )
    parser.add_argument(
        "--ledger",
        type=str,
        default=None,
        help="Path to .citc/session_usage.jsonl ledger",
    )
    parser.add_argument(
        "--max-budget-usd",
        type=float,
        default=2.00,
        help="Session monetary budget cap in USD (default: $2.00)",
    )
    parser.add_argument(
        "--usd-inr-rate",
        type=float,
        default=86.50,
        help="USD to INR conversion rate (default: 86.50)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON report on stdout",
    )

    subparsers = parser.add_subparsers(dest="subcommand", required=False)
    record_p = subparsers.add_parser("record", help="Record turn usage to ledger")
    record_p.add_argument("--model", type=str, required=True, help="Model identifier")
    record_p.add_argument("--uncached-in", type=int, default=0, help="Uncached input tokens")
    record_p.add_argument("--cached-in", type=int, default=0, help="Cached input tokens")
    record_p.add_argument("--out", type=int, default=0, help="Output tokens")
    record_p.add_argument("--thinking", type=int, default=0, help="Thinking tokens")

    args = parser.parse_args()

    repo_root = Path.cwd()
    if ".citc" in repo_root.parts:
        idx = repo_root.parts.index(".citc")
        repo_root = Path(*repo_root.parts[:idx])

    ledger_path = Path(args.ledger) if args.ledger else (repo_root / ".citc" / "session_usage.jsonl")

    if args.subcommand == "record":
        try:
            entry = record_turn_usage(
                ledger_path=ledger_path,
                model=args.model,
                uncached_input_tokens=args.uncached_in,
                cached_input_tokens=args.cached_in,
                output_tokens=args.out,
                thinking_tokens=args.thinking,
            )
            if args.json:
                print(json.dumps(entry.to_dict(), indent=2))
            else:
                print(f"Recorded Turn #{entry.turn_index} | Model: {entry.model} | Hash: {entry.hash[:16]}...")
            return 0
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    # Compute audit report
    report = compute_session_cost(
        ledger_path=ledger_path,
        max_budget_usd=Decimal(str(args.max_budget_usd)),
        usd_to_inr_rate=Decimal(str(args.usd_inr_rate)),
    )

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        status_str = "BREACHED" if report.budget_breached else "HEALTHY"
        integrity_str = "VERIFIED" if report.integrity_verified else "COMPROMISED"
        print(f"SESSION_COST_USD: ${report.cost_usd} USD (₹{report.cost_inr} INR)")
        print(f"COMPUTE_MOL:     {report.compute_mol} mol ({report.cumulative_tokens:,} raw tokens)")
        print(f"BUDGET_REMAIN:   ${report.budget_remaining_usd} USD (Cap: ${report.max_budget_usd})")
        print(f"INTEGRITY:       {integrity_str}")
        print(f"STATUS:          {status_str} (Exit Code {report.exit_code})")

    return report.exit_code


@dataclass(frozen=True)
class UnitEconomicsReport:
    """Google SRE Unit Economics: Cost per SLI-compliant successful task."""

    total_cost_usd: Decimal
    total_cost_inr: Decimal
    successful_tasks: int
    failed_tasks: int
    slo_breaches: int
    cost_per_successful_task_usd: Decimal
    cost_per_successful_task_inr: Decimal
    efficiency_status: str


def compute_unit_economics(
    total_cost_usd: Decimal,
    total_cost_inr: Decimal,
    successful_tasks: int,
    failed_tasks: int = 0,
    slo_breaches: int = 0,
) -> UnitEconomicsReport:
    """Computes Cost Per Successful Task; penalizes zero-success or SLO-breaching runs."""
    if successful_tasks <= 0:
        return UnitEconomicsReport(
            total_cost_usd=total_cost_usd,
            total_cost_inr=total_cost_inr,
            successful_tasks=0,
            failed_tasks=failed_tasks,
            slo_breaches=slo_breaches,
            cost_per_successful_task_usd=total_cost_usd,
            cost_per_successful_task_inr=total_cost_inr,
            efficiency_status="NO_SUCCESSFUL_TASKS",
        )
    unit_usd = (total_cost_usd / Decimal(successful_tasks)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    unit_inr = (total_cost_inr / Decimal(successful_tasks)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    status = "WASTEFUL" if (slo_breaches > 0 or failed_tasks > successful_tasks) else "HEALTHY"
    return UnitEconomicsReport(
        total_cost_usd=total_cost_usd,
        total_cost_inr=total_cost_inr,
        successful_tasks=successful_tasks,
        failed_tasks=failed_tasks,
        slo_breaches=slo_breaches,
        cost_per_successful_task_usd=unit_usd,
        cost_per_successful_task_inr=unit_inr,
        efficiency_status=status,
    )


# Local Borg-equivalent compute rates (GCP e2/n2-standard-equivalent per-second rates)
CPU_USD_PER_SEC = Decimal("0.000009")       # ~$0.0324 / vCPU-hr
RAM_USD_PER_GB_SEC = Decimal("0.0000012")   # ~$0.0043 / GB-hr
WALL_USD_PER_SEC = Decimal("0.000001")      # baseline orchestration slot


@dataclass(frozen=True)
class LocalResourceCost:
    """Deterministic local CPU, RAM, and wall-clock compute cost."""

    cpu_sec: Decimal
    peak_rss_mb: Decimal
    wall_clock_sec: Decimal
    compute_cost_usd: Decimal
    compute_cost_inr: Decimal


def compute_local_resource_cost(
    cpu_sec: float | Decimal,
    peak_rss_mb: float | Decimal,
    wall_clock_sec: float | Decimal,
    fx_rate: Decimal = DEFAULT_USD_TO_INR,
) -> LocalResourceCost:
    """Computes deterministic local CPU/RAM/wall-clock cost using Decimal math."""
    c_sec = max(Decimal("0"), Decimal(str(cpu_sec)))
    rss_mb = max(Decimal("0"), Decimal(str(peak_rss_mb)))
    w_sec = max(Decimal("0"), Decimal(str(wall_clock_sec)))
    ram_gb_sec = (rss_mb / Decimal("1024")) * w_sec
    usd = (
        c_sec * CPU_USD_PER_SEC
        + ram_gb_sec * RAM_USD_PER_GB_SEC
        + w_sec * WALL_USD_PER_SEC
    ).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    inr = (usd * fx_rate).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return LocalResourceCost(
        cpu_sec=c_sec.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP),
        peak_rss_mb=rss_mb.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP),
        wall_clock_sec=w_sec.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP),
        compute_cost_usd=usd,
        compute_cost_inr=inr,
    )


def measure_local_resource_cost(wall_clock_sec: float) -> LocalResourceCost:
    """Measures current process CPU + peak RSS via resource.getrusage."""
    import resource

    ru = resource.getrusage(resource.RUSAGE_SELF)
    cpu_sec = float(ru.ru_utime) + float(ru.ru_stime)
    # macOS ru_maxrss is in bytes; Linux is in KiB
    rss_mb = float(ru.ru_maxrss) / (1024.0 * 1024.0) if sys.platform == "darwin" else float(ru.ru_maxrss) / 1024.0
    return compute_local_resource_cost(cpu_sec=cpu_sec, peak_rss_mb=rss_mb, wall_clock_sec=wall_clock_sec)


@dataclass(frozen=True)
class SpanCostAttribution:
    """Dapper per-subagent / per-tool-call span cost attribution record."""

    trace_id: str
    span_id: str
    parent_span_id: Optional[str]
    subagent_role: str
    tool_name: str
    cost_usd: Decimal
    exit_code: int


def attribute_span_cost(
    subagent_role: str,
    tool_name: str,
    cost_usd: Decimal,
    ledger_path: Optional[Path] = None,
    trace_id: Optional[str] = None,
    span_id: Optional[str] = None,
    parent_span_id: Optional[str] = None,
) -> SpanCostAttribution:
    """Attributes cost to active Dapper span (subagent/tool_call); alerts & heals on exit 1."""
    from base.trace import generate_span_id, generate_trace_id, get_current_span

    active = get_current_span()
    resolved_trace = trace_id or (active.trace_id if active else generate_trace_id())
    resolved_span = span_id or (active.span_id if active else generate_span_id())
    resolved_parent = parent_span_id if parent_span_id is not None else (active.parent_span_id if active else None)

    exit_code = 0 if cost_usd >= Decimal("0") else 1
    if exit_code == 1:
        try:
            from production.metascuba_alert import send_slack_alert

            send_slack_alert(
                title="🚨 Dapper Span Cost Attribution Breach (Exit 1)",
                message=f"subagent={subagent_role} tool={tool_name} trace={resolved_trace} cost=${cost_usd}",
                severity="CRITICAL",
                canonical_pillar="Pillar 8 (Dapper Span Attribution)",
            )
        except Exception:
            pass
        try:
            from production.headless_healer import trigger_headless_heal

            trigger_headless_heal(f"dapper_span_cost_breach:{subagent_role}:{tool_name}")
        except Exception:
            pass

    if ledger_path is not None:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        rec = {
            "trace_id": resolved_trace,
            "span_id": resolved_span,
            "parent_span_id": resolved_parent,
            "subagent_role": subagent_role,
            "tool_name": tool_name,
            "cost_usd": str(cost_usd),
            "exit_code": exit_code,
        }
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")

    return SpanCostAttribution(
        trace_id=resolved_trace,
        span_id=resolved_span,
        parent_span_id=resolved_parent,
        subagent_role=subagent_role,
        tool_name=tool_name,
        cost_usd=cost_usd,
        exit_code=exit_code,
    )


if __name__ == "__main__":
    sys.exit(main())
