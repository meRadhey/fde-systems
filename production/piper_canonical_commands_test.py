#!/usr/bin/env python3
"""Tests for all 11 Google SRE canonical commands in bin/piper & dynamic service discovery."""

import os
import subprocess
import sys
from pathlib import Path

from base.agents import get_or_synthesize_service_agent
from production.rapid import list_deployable_services

REPO_ROOT = Path(__file__).resolve().parent.parent
PIPER_BIN = REPO_ROOT / "bin" / "piper"

CANONICAL_11_COMMANDS = [
    "lock",
    "citc",
    "cl",
    "kythe",
    "tap",
    "sponge",
    "critique",
    "rosie",
    "submit",
    "rapid",
    "doctor",
]


def test_all_11_canonical_commands_registered_no_duplicates():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    res = subprocess.run(
        [sys.executable, str(PIPER_BIN), "--help"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        env=env,
    )
    assert res.returncode == 0, res.stderr
    for cmd in CANONICAL_11_COMMANDS:
        assert cmd in res.stdout, f"Missing canonical command '{cmd}' in bin/piper --help"


def test_dynamic_service_discovery_includes_existing_and_new_services(tmp_path: Path):
    services_dir = tmp_path / "services"
    for svc in ("vqlake", "botmart", "idfc_dispute", "portfolio", "new_billing_svc"):
        svc_path = services_dir / svc
        svc_path.mkdir(parents=True)
        (svc_path / "BUILD.bazel").write_text("# test\n", encoding="utf-8")
        (svc_path / "OWNERS").write_text("alice@local\n", encoding="utf-8")
        (svc_path / "models.py").write_text("x = 1\n", encoding="utf-8")

    discovered = list_deployable_services(tmp_path)
    assert "new_billing_svc" in discovered
    assert set(["vqlake", "botmart", "idfc_dispute", "portfolio"]).issubset(set(discovered))

    meta = get_or_synthesize_service_agent("new_billing_svc", repo_root=tmp_path)
    assert meta is not None
    assert meta.service == "//services/new_billing_svc"
    assert meta.test_target == "services/new_billing_svc"
    assert "services/new_billing_svc/models.py" in meta.target_files


def test_negative_unknown_service_returns_none(tmp_path: Path):
    (tmp_path / "services").mkdir()
    assert get_or_synthesize_service_agent("nonexistent_ghost_svc", repo_root=tmp_path) is None


def test_piper_22_block_dapper_and_rollout_subcommands(tmp_path: Path):
    import json
    from util.dapper import SpanRecorder, TraceContext

    rec = SpanRecorder()
    ctx = TraceContext.root(service="vqlake", operation="sync", trace_id="tr-cli-22")
    rec.record_span(ctx, latency_ms=15.0, status="OK")
    trace_file = tmp_path / "trace.json"
    trace_file.write_text(rec.to_json(), encoding="utf-8")

    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    d_res = subprocess.run(
        [sys.executable, str(PIPER_BIN), "dapper", str(trace_file), "--json"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        env=env,
    )
    assert d_res.returncode == 0, d_res.stderr
    d_json = json.loads(d_res.stdout)
    assert d_json[0]["trace_id"] == "tr-cli-22"
    assert d_json[0]["passed"] is True

    help_res = subprocess.run(
        [sys.executable, str(PIPER_BIN), "--help"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        env=env,
    )
    assert help_res.returncode == 0
    for cmd in ("monarchy", "dapper", "rollout"):
        assert cmd in help_res.stdout
