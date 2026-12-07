#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""End-to-End Live Outage Simulation & Verified Slack Receipt Test.

Simulates a multi-service wire-mismatch + retry-storm outage in an isolated
tmp_path sandbox:
  Dapper Trace -> 3 Forensic Scouts -> Schema/Test Guard Fail ->
  Surgeon Minimal Diff -> Progressive Rollout (Rollback -> 1->5->25->100%) ->
  Verified Slack Block Kit Receipt (mocked transport, --disable-socket safe).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List
from unittest.mock import patch

from production.progressive_rollout import PROGRESSIVE_STAGES, ProgressiveRolloutController
from production.runtime_guards import SchemaWireSpec, evaluate_schema_wire_guard
from production.slack_notifier import send_slack_alert
from util.dapper import SpanRecorder, TraceContext
from util.monarchy import ConfigScout, KingOrchestrator, ScoutAgent

VALID_DIGEST = "sha256:" + "b" * 64


def _clean_git_env() -> Dict[str, str]:
    env = os.environ.copy()
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"):
        env.pop(var, None)
    return env


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
        env=_clean_git_env(),
    )
    return res.stdout.strip()


def _healthy_stage_metrics() -> Dict[str, Dict[str, Any]]:
    err = [0.001 + (i % 3) * 0.0001 for i in range(25)]
    lat = [22.0 + (i % 4) * 0.5 for i in range(25)]
    return {
        "error_rate": {
            "baseline_samples": err,
            "canary_samples": err,
            "direction": "LOWER_IS_BETTER",
            "critical": True,
            "weight": 2.0,
            "max_regression_pct": 10.0,
        },
        "p95_latency_ms": {
            "baseline_samples": lat,
            "canary_samples": lat,
            "direction": "LOWER_IS_BETTER",
            "critical": True,
            "weight": 1.0,
            "max_regression_pct": 15.0,
        },
    }


def _spiking_stage_metrics() -> Dict[str, Dict[str, Any]]:
    base_err = [0.001 + (i % 3) * 0.0001 for i in range(25)]
    spike_err = [0.25 + (i % 5) * 0.02 for i in range(25)]
    lat = [22.0 + (i % 4) * 0.5 for i in range(25)]
    return {
        "error_rate": {
            "baseline_samples": base_err,
            "canary_samples": spike_err,
            "direction": "LOWER_IS_BETTER",
            "critical": True,
            "weight": 2.0,
            "max_regression_pct": 10.0,
        },
        "p95_latency_ms": {
            "baseline_samples": lat,
            "canary_samples": lat,
            "direction": "LOWER_IS_BETTER",
            "critical": True,
            "weight": 1.0,
            "max_regression_pct": 15.0,
        },
    }


def _build_outage_sandbox(tmp_path: Path) -> Dict[str, Any]:
    (tmp_path / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
    (tmp_path / "BUILD.bazel").write_text("# root\n", encoding="utf-8")
    (tmp_path / "PRESUBMIT.py").write_text("print('PRESUBMIT_OK')\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\n'
        'addopts = "-q --disable-socket"\n'
        'pythonpath = ["."]\n'
        'python_files = ["*_test.py", "test_*.py"]\n',
        encoding="utf-8",
    )
    harness_dir = tmp_path / ".agents" / "scripts"
    harness_dir.mkdir(parents=True, exist_ok=True)
    (harness_dir / "session_close_harness.py").write_text("# harness\n", encoding="utf-8")

    for pkg in ("base", "net", "util", "production", "scripts", "tools", "bin", "g3doc", ".agents"):
        d = tmp_path / pkg
        d.mkdir(parents=True, exist_ok=True)
        (d / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
        (d / "BUILD.bazel").write_text("# pkg\n", encoding="utf-8")

    services_root = tmp_path / "services"
    services_root.mkdir(parents=True, exist_ok=True)
    (services_root / "__init__.py").write_text("", encoding="utf-8")

    svc = services_root / "vqlake"
    svc.mkdir(parents=True, exist_ok=True)
    (svc / "OWNERS").write_text("sre@google.com\n", encoding="utf-8")
    (svc / "BUILD.bazel").write_text(
        'package(default_visibility = ["//visibility:private"])\n'
        "# __init__.py ledger.py caller.py ledger_test.py\n",
        encoding="utf-8",
    )
    (svc / "__init__.py").write_text("", encoding="utf-8")

    good_proto = (
        'syntax = "proto3";\n'
        "message InvoiceWire {\n"
        "  int64 amount_paise = 1;\n"
        "  string currency = 2;\n"
        "}\n"
    )
    (svc / "wire_schema.proto").write_text(good_proto, encoding="utf-8")
    (svc / "retry_config.json").write_text(
        json.dumps({"max_retries": 2, "backoff_ms": 100, "jitter": True, "timeout_ms": 1000}),
        encoding="utf-8",
    )
    (svc / "ledger.py").write_text(
        '"""VQLake invoice ledger calculation module."""\n\n\n'
        "def compute_invoice_total(qty: int, rate: int) -> int:\n"
        '    """Computes invoice ledger total amount for vqlake."""\n'
        "    return qty * rate\n",
        encoding="utf-8",
    )
    (svc / "caller.py").write_text(
        "from services.vqlake.ledger import compute_invoice_total\n\n\n"
        "def build_payload(qty: int, rate: int) -> dict:\n"
        '    return {"amount": compute_invoice_total(qty, rate), "currency": "INR"}\n',
        encoding="utf-8",
    )
    (svc / "ledger_test.py").write_text(
        "from services.vqlake.caller import build_payload\n"
        "from services.vqlake.ledger import compute_invoice_total\n\n\n"
        "def test_invoice_math():\n"
        "    assert compute_invoice_total(4, 50) == 200\n"
        '    assert build_payload(4, 50) == {"amount": 200, "currency": "INR"}\n',
        encoding="utf-8",
    )

    _git(tmp_path, "init", "-b", "master")
    _git(tmp_path, "config", "user.email", "sre@google.com")
    _git(tmp_path, "config", "user.name", "SRE Bot")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "baseline green vqlake")

    # Introduce culprit commit causing wire-mismatch + retry storm outage
    bad_proto = (
        'syntax = "proto3";\n'
        "message InvoiceWire {\n"
        "  int64 amount_paise = 1;\n"
        "  int32 currency = 2;\n"
        "}\n"
    )
    (svc / "wire_schema.proto").write_text(bad_proto, encoding="utf-8")
    (svc / "retry_config.json").write_text(
        json.dumps(
            {
                "max_retries": 10,
                "backoff_ms": 0,
                "jitter": False,
                "timeout_ms": 4000,
                "upstream_timeout_ms": 8000,
                "feature_flags": {"disable_circuit_breaker": True},
            }
        ),
        encoding="utf-8",
    )
    (svc / "ledger.py").write_text(
        '"""VQLake invoice ledger calculation module."""\n\n\n'
        "def compute_invoice_total(qty: int, rate: int) -> int:\n"
        '    """Computes invoice ledger total amount for vqlake."""\n'
        "    return qty + rate  # culprit regression\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "culprit: break wire type and crank retries")
    culprit_sha = _git(tmp_path, "rev-parse", "HEAD")

    return {
        "repo": tmp_path,
        "good_proto": good_proto,
        "bad_proto": bad_proto,
        "culprit_sha": culprit_sha,
    }


import pytest


@pytest.mark.slow
def test_live_outage_e2e_to_verified_slack_receipt(tmp_path: Path):
    env = _build_outage_sandbox(tmp_path)
    repo: Path = env["repo"]

    # 1. Dapper Distributed Trace capturing multi-service outage + wire corruption
    recorder = SpanRecorder()
    root_ctx = TraceContext.root(
        service="vqlake",
        operation="create_invoice",
        trace_id="dapper-outage-e2e-001",
    )
    recorder.record_span(root_ctx, start_ts_ms=1000.0, end_ts_ms=1920.0, latency_ms=920.0, status="ERROR", error="DownstreamRetryStorm")

    botmart_ctx = root_ctx.child_context(service="botmart", operation="enrich_lead", latency_ms=45.0)
    recorder.record_span(botmart_ctx, start_ts_ms=1010.0, end_ts_ms=1055.0, latency_ms=45.0, status="OK")

    wire_ctx = root_ctx.child_context(service="idfc_dispute", operation="encode_wire", latency_ms=810.0)
    recorder.record_span(
        wire_ctx,
        start_ts_ms=1060.0,
        end_ts_ms=1870.0,
        latency_ms=810.0,
        status="ERROR",
        error="WireTypeMismatch on field 2",
        wire_payload_hex="08c8011001",
        tags={
            "expected_schema": {"1": "int64", "2": "string"},
            "json_payload": '{"amount": "broken_str"}',
            "expected_json_schema": {"amount": "int", "currency": "str"},
        },
    )

    # 2. Monarchy 3 Forensic Scouts consume Dapper trace & pinpoint root causes
    scout_rep = ScoutAgent().recon(
        intent="vqlake invoice ledger compute_invoice_total",
        repo_root=repo,
        trace_recorder=recorder,
        trace_id="dapper-outage-e2e-001",
    )
    assert scout_rep.exit_code == 0
    assert scout_rep.dapper_trace is not None
    assert scout_rep.dapper_trace["passed"] is False
    assert scout_rep.dapper_trace["services_touched"] == ["vqlake", "botmart", "idfc_dispute"]
    assert scout_rep.cl_findings[0]["sha"] == env["culprit_sha"]
    assert scout_rep.cl_findings[0]["touches_target"] is True
    assert any(f["kind"] == "WIRE_TYPE_MISMATCH" for f in scout_rep.forensic_findings)
    assert any(f["kind"] == "JSON_TYPE_MISMATCH" for f in scout_rep.forensic_findings)
    assert any(f["kind"] == "RETRY_STORM_RISK" for f in scout_rep.config_findings)
    assert any(f["kind"] == "RISKY_FEATURE_FLAG" for f in scout_rep.config_findings)

    # 3. Guard failing tests + Schema & Wire Breaking Gate (pre-fix Exit Code 1)
    pre_test = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "services/vqlake/ledger_test.py", "--disable-socket"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    assert pre_test.returncode != 0

    breaking_gate = evaluate_schema_wire_guard(
        SchemaWireSpec(
            schema_pairs=[
                {
                    "path": "services/vqlake/wire_schema.proto",
                    "old_content": env["good_proto"],
                    "new_content": env["bad_proto"],
                }
            ]
        )
    )
    assert breaking_gate.passed is False
    assert breaking_gate.exit_code == 1
    assert any("PROTO_TYPE_CHANGED" in v for v in breaking_gate.violations)

    # 4. Surgeon minimal AST-verified diff + Guard certification
    fixed_ledger = (
        '"""VQLake invoice ledger calculation module."""\n\n\n'
        "def compute_invoice_total(qty: int, rate: int) -> int:\n"
        '    """Computes invoice ledger total amount for vqlake."""\n'
        "    return qty * rate\n"
    )
    (repo / "services" / "vqlake" / "wire_schema.proto").write_text(env["good_proto"], encoding="utf-8")
    (repo / "services" / "vqlake" / "retry_config.json").write_text(
        json.dumps({"max_retries": 2, "backoff_ms": 100, "jitter": True, "timeout_ms": 1000}),
        encoding="utf-8",
    )

    king_receipt = KingOrchestrator().execute(
        intent="vqlake invoice ledger compute_invoice_total",
        repo_root=repo,
        proposed_edits={"services/vqlake/ledger.py": fixed_ledger},
        dry_run=False,
        trace_recorder=recorder,
        trace_id="dapper-outage-e2e-001",
    )
    assert king_receipt.passed is True
    assert king_receipt.exit_code == 0
    assert king_receipt.surgeon is not None and king_receipt.surgeon.status == "APPLIED"
    assert king_receipt.guard is not None and king_receipt.guard.passed is True
    assert ConfigScout().scan(repo, target_service="services/vqlake") == []

    # 5. Progressive Rollout Controller: spike triggers rollback, post-fix promotes 1->5->25->100%
    ledger = [{"release_id": "v1.0.0", "artifact_digest": VALID_DIGEST, "status": "VERIFIED_HEALTHY"}]
    controller = ProgressiveRolloutController()

    bad_rollout = controller.run(
        service="vqlake",
        current_release="v1.0.0",
        target_release="v1.1.0-broken",
        stage_metrics={
            "1%": _healthy_stage_metrics(),
            "5%": _spiking_stage_metrics(),
            "25%": _healthy_stage_metrics(),
            "100%": _healthy_stage_metrics(),
        },
        release_ledger=ledger,
    )
    assert bad_rollout.status == "ROLLED_BACK"
    assert bad_rollout.rollback_triggered is True
    assert bad_rollout.exit_code == 1

    good_rollout = controller.run(
        service="vqlake",
        current_release="v1.0.0",
        target_release="v1.1.1-fixed",
        stage_metrics={s: _healthy_stage_metrics() for s in PROGRESSIVE_STAGES},
        release_ledger=ledger,
    )
    assert good_rollout.status == "COMPLETED"
    assert good_rollout.final_traffic_pct == 100
    assert good_rollout.passed is True
    assert good_rollout.exit_code == 0

    # 6. Verified Slack Receipt via mocked transport (zero network egress)
    captured_requests: List[Dict[str, Any]] = []

    class _FakeSlackResp:
        def __enter__(self) -> "_FakeSlackResp":
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def read(self) -> bytes:
            return json.dumps({"ok": True, "ts": "1765000000.000100"}).encode("utf-8")

    def _fake_urlopen(req, timeout=10):
        payload = json.loads(req.data.decode("utf-8"))
        captured_requests.append({"url": req.full_url, "payload": payload})
        return _FakeSlackResp()

    receipt_msg = (
        f"*Trace ID:* `{scout_rep.dapper_trace['trace_id']}`\n"
        f"*Culprit CL:* `{env['culprit_sha'][:10]}`\n"
        f"*Scouts:* CL={len(scout_rep.cl_findings)} Forensic={len(scout_rep.forensic_findings)} Config={len(scout_rep.config_findings)}\n"
        f"*Surgeon Diff:* `{king_receipt.surgeon.diff_lines} lines` (`{king_receipt.surgeon.status}`)\n"
        f"*Rollout:* `1% -> 5% -> 25% -> 100%` (`{good_rollout.status}`)"
    )

    with patch("production.slack_notifier.urllib.request.urlopen", side_effect=_fake_urlopen):
        delivered = send_slack_alert(
            title="Outage Resolved & Promoted 100%",
            message=receipt_msg,
            severity="INFO",
            broken_path=scout_rep.target_file,
            canonical_pillar="Pillar 19 + Monarchy 22-Block",
            root_cause="WireTypeMismatch (field 2) + Retry Storm (max_retries=10)",
            token="mock-test-token",
        )

    assert delivered is True
    assert len(captured_requests) == 1
    sent = captured_requests[0]
    assert sent["url"] == "https://slack.com/api/chat.postMessage"
    blocks_json = json.dumps(sent["payload"]["blocks"])
    assert "dapper-outage-e2e-001" in blocks_json
    assert "1% -> 5% -> 25% -> 100%" in blocks_json
    assert "WireTypeMismatch" in blocks_json
    print(json.dumps({"slack_receipt_verified": True, "http": sent}, indent=2))
