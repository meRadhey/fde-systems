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
    from production.session_cost import record_turn_usage

    usage = tmp_path / "session_usage.jsonl"
    record_turn_usage(
        ledger_path=usage,
        model="gemini-3.8-flash",
        uncached_input_tokens=1000,
        cached_input_tokens=0,
        output_tokens=200,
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
    assert "[UNIT_ECONOMICS_JSON]" in proc.stdout


def test_cost_receipt_v2_pydantic_schema_strict() -> None:
    from pydantic import ValidationError
    from tools.cost_receipt import CostReceiptV2, UnitEconomicsReceipt

    ue = UnitEconomicsReceipt(
        cumulative_cost_usd=0.00027,
        cumulative_cost_inr=0.02,
        successful_tasks=1,
        failed_tasks=0,
        slo_breaches=0,
        cost_per_successful_task_usd=0.00027,
        cost_per_successful_task_inr=0.02,
        efficiency_status="HEALTHY",
    )
    receipt = CostReceiptV2(
        status="PASS",
        model="gemini-3.8-flash",
        input_tokens=1000,
        cached_tokens=0,
        output_tokens=200,
        cost_usd=0.00027,
        cost_inr=0.02,
        budget_remaining_usd=1.99973,
        budget_breached=False,
        integrity_verified=True,
        turns_recorded=1,
        unit_economics=ue,
    )
    assert receipt.schema_version == "2.0"

    with pytest.raises(ValidationError):
        UnitEconomicsReceipt(
            cumulative_cost_usd=0.01,
            cumulative_cost_inr=0.86,
            successful_tasks=1,
            cost_per_successful_task_usd=0.01,
            cost_per_successful_task_inr=0.86,
            efficiency_status="HEALTHY",
            unexpected_field="forbid_me",
        )


def test_cost_receipt_cli_valid_outputs_deterministic_unit_economics_json_exit_0(
    tmp_path: Path,
) -> None:
    import subprocess
    import sys
    from production.session_cost import record_turn_usage
    from tools.cost_receipt import CostReceiptV2

    usage = tmp_path / "session_usage.jsonl"
    record_turn_usage(
        ledger_path=usage,
        model="gemini-3.8-flash",
        uncached_input_tokens=2000,
        cached_input_tokens=500,
        output_tokens=400,
    )
    root = Path(__file__).resolve().parents[1]
    proc1 = subprocess.run(
        [sys.executable, str(root / "tools" / "cost_receipt.py"), str(usage), "--json"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    proc2 = subprocess.run(
        [sys.executable, str(root / "tools" / "cost_receipt.py"), str(usage), "--json"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc1.returncode == 0
    assert proc2.returncode == 0
    assert proc1.stdout == proc2.stdout

    parsed = CostReceiptV2.model_validate(json.loads(proc1.stdout))
    assert parsed.status == "PASS"
    assert parsed.model == "gemini-3.8-flash"
    assert parsed.unit_economics.efficiency_status == "HEALTHY"
    assert parsed.unit_economics.successful_tasks >= 1


def test_cost_receipt_cli_breach_triggers_headless_healer_and_exits_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import sys
    from unittest.mock import MagicMock
    from production.session_cost import record_turn_usage
    from tools import cost_receipt

    # 1. Subprocess end-to-end breach test against isolated stub repo-root (corrupt JSONL)
    stub_prod = tmp_path / "production"
    stub_prod.mkdir(parents=True, exist_ok=True)
    marker = tmp_path / "healer_triggered.txt"
    (stub_prod / "headless_healer.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('healed', encoding='utf-8')\n",
        encoding="utf-8",
    )
    bad_usage = tmp_path / "corrupt_usage.jsonl"
    bad_usage.write_text("{corrupt_json\n", encoding="utf-8")

    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [
            sys.executable,
            str(root / "tools" / "cost_receipt.py"),
            str(bad_usage),
            "--repo-root",
            str(tmp_path),
            "--json",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "COST_RECEIPT_BREACH" in proc.stderr
    # Give spawned stub process a tiny bounded moment if non-blocking Popen
    import time

    for _ in range(40):
        if marker.is_file():
            break
        time.sleep(0.05)
    assert marker.is_file() and marker.read_text(encoding="utf-8") == "healed"

    # 2. Budget breach via main() with mocked subprocess.Popen
    breach_usage = tmp_path / "budget_breach.jsonl"
    record_turn_usage(
        ledger_path=breach_usage,
        model="gemini-3.1-pro-preview",
        uncached_input_tokens=2_000_000,
        cached_input_tokens=0,
        output_tokens=200_000,
    )
    mock_popen = MagicMock()
    monkeypatch.setattr(cost_receipt.subprocess, "Popen", mock_popen)
    monkeypatch.delenv("_HEADLESS_HEAL_ACTIVE", raising=False)
    monkeypatch.delenv("FDE_DISABLE_AUTO_HEAL", raising=False)

    rc = cost_receipt.main([str(breach_usage), "--repo-root", str(tmp_path), "--json"])
    assert rc == 1
    mock_popen.assert_called_once()
    cmd = mock_popen.call_args[0][0]
    assert any("headless_healer.py" in str(part) for part in cmd)


def test_hooks_json_wires_cost_receipt_stop_hook() -> None:
    root = Path(__file__).resolve().parents[1]
    hooks = json.loads((root / ".agents" / "hooks.json").read_text(encoding="utf-8"))
    stop_hooks = hooks.get("fde-monorepo-gates", {}).get("Stop", [])
    cmds = [item.get("command", "") for item in stop_hooks if isinstance(item, dict)]
    assert any("tools/cost_receipt.py" in cmd and "--json" in cmd for cmd in cmds)
