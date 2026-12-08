#!/usr/bin/env python3
"""Unit tests for tools/cost_receipt.py."""

from __future__ import annotations

import json
from pathlib import Path
import pytest

from tools.cost_receipt import (
    compute_cost_usd_inr,
    format_cost_receipt,
    latest_session_cost_receipt,
)


def test_exact_cost_math() -> None:
    # in_tok=1_500_000, cached_tok=500_000 -> uncached=1_000_000
    # gemini-3.8-flash: r_in=0.15, r_cache=0.0375, r_out=0.60
    # usd = (1.0 * 0.15) + (0.5 * 0.0375) + (0.25 * 0.60) = 0.15 + 0.01875 + 0.15 = 0.31875
    usd, inr = compute_cost_usd_inr(
        in_tok=1_500_000,
        cached_tok=500_000,
        out_tok=250_000,
        model="gemini-3.8-flash",
        fx_rate=86.5,
    )
    assert abs(usd - 0.31875) < 1e-9
    assert abs(inr - (0.31875 * 86.5)) < 1e-9

    receipt = format_cost_receipt(1_500_000, 500_000, 250_000, "gemini-3.8-flash", fx_rate=86.5)
    assert receipt == "[COST_RECEIPT] tokens(in=1500000, cached=500000, out=250000) | $0.3187 USD (₹27.57 INR) | model=gemini-3.8-flash" or receipt == "[COST_RECEIPT] tokens(in=1500000, cached=500000, out=250000) | $0.3188 USD (₹27.57 INR) | model=gemini-3.8-flash"


def test_unmapped_model_shouts_cost_unknown() -> None:
    with pytest.raises(ValueError, match="COST_UNKNOWN"):
        compute_cost_usd_inr(1000, 0, 500, model="unknown-model-99")

    receipt = format_cost_receipt(1000, 0, 500, model="unknown-model-99")
    assert "COST_UNKNOWN" in receipt


def test_latest_session_cost_receipt_reads_jsonl(tmp_path: Path) -> None:
    usage = tmp_path / "session_usage.jsonl"
    usage.write_text(
        json.dumps({
            "model": "gemini-3.5-flash-lite",
            "uncached_input_tokens": 1000,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
        }) + "\n",
        encoding="utf-8",
    )
    out = latest_session_cost_receipt(usage)
    assert out.startswith("[COST_RECEIPT] tokens(in=1000, cached=0, out=0)")
    assert "model=gemini-3.5-flash-lite" in out


def test_cost_receipt_includes_latency_ms(tmp_path: Path) -> None:
    out = format_cost_receipt(1000, 0, 500, "gemini-3.8-flash", latency_ms=142.5)
    assert "latency=142.5ms" in out

    usage = tmp_path / "session_usage.jsonl"
    usage.write_text(
        json.dumps(
            {
                "model": "gemini-3.8-flash",
                "uncached_input_tokens": 1000,
                "cached_input_tokens": 0,
                "output_tokens": 500,
                "latency_ms": 88.2,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert "latency=88.2ms" in latest_session_cost_receipt(usage)
    assert "latency=250.0ms" in latest_session_cost_receipt(usage, latency_ms=250.0)


def test_presubmit_rejects_service_without_cost_receipt_enforcement(tmp_path: Path) -> None:
    import PRESUBMIT

    for pkg in ("bin", "scripts", ".agents"):
        (tmp_path / pkg).mkdir(parents=True)
        (tmp_path / pkg / "BUILD.bazel").write_text("# ok\n", encoding="utf-8")
        (tmp_path / pkg / "OWNERS").write_text("*\n", encoding="utf-8")

    svc = tmp_path / "services" / "fake_svc"
    svc.mkdir(parents=True)
    (svc / "AGENTS.md").write_text("# //services/fake_svc\n", encoding="utf-8")
    (svc / "GEMINI.md").write_text("# gemini\n", encoding="utf-8")
    (svc / "OWNERS").write_text("*\n", encoding="utf-8")
    (svc / "BUILD.bazel").write_text('package(default_visibility = ["//visibility:private"])\n', encoding="utf-8")
    (svc / "slo.json").write_text("{}\n", encoding="utf-8")
    (svc / "CONTEXT.md").write_text("# ctx\n", encoding="utf-8")

    assert PRESUBMIT.check_service_canonical_parity(tmp_path) is False


def test_daemons_wire_cost_receipt_with_latency_ms() -> None:
    root = Path(__file__).resolve().parents[1]
    for rel in ("production/watchdog_daemon.py", "production/headless_healer.py"):
        src = (root / rel).read_text(encoding="utf-8")
        assert "latest_session_cost_receipt" in src, f"{rel} missing latest_session_cost_receipt"
        assert "latency_ms=" in src, f"{rel} missing latency_ms= wiring"


def test_latest_session_cost_receipt_skips_trailing_zero_deterministic(tmp_path: Path) -> None:
    usage = tmp_path / "session_usage.jsonl"
    usage.write_text(
        json.dumps({"uncached_input_tokens": 5000, "cached_input_tokens": 0, "output_tokens": 500, "model": "gemini-3.8-flash"})
        + "\n"
        + json.dumps({"uncached_input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "model": "deterministic"})
        + "\n",
        encoding="utf-8",
    )
    out = latest_session_cost_receipt(usage, latency_ms=12.5)
    assert "model=gemini-3.8-flash" in out
    assert "tokens(in=5000, cached=0, out=500)" in out
    assert "latency=12.5ms" in out


def test_piper_emit_post_submit_telemetry_wired() -> None:
    root = Path(__file__).resolve().parents[1]
    src = (root / "bin" / "piper").read_text(encoding="utf-8")
    assert "def _emit_post_submit_telemetry(" in src
    assert "[COMPLETE_SLO]" in src
    assert "[UNIT_ECONOMICS]" in src
    assert "latest_session_cost_receipt" in src


def test_cost_receipt_cli_emits_slo_and_unit_economics(tmp_path: Path) -> None:
    import subprocess
    import sys

    usage = tmp_path / "session_usage.jsonl"
    usage.write_text(
        json.dumps({"uncached_input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 200, "model": "gemini-3.8-flash"})
        + "\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, str(root / "tools" / "cost_receipt.py"), str(usage)],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "[COST_RECEIPT]" in proc.stdout
    assert "[COMPLETE_SLO]" in proc.stdout
    assert "[UNIT_ECONOMICS]" in proc.stdout
