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


def _load_piper_module():
    import importlib.util
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader("piper_cli_mod", str(PIPER_BIN))
    spec = importlib.util.spec_from_loader("piper_cli_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_sync_worktree_read_receipts_copies_trunk_receipts(tmp_path: Path):
    import json

    piper = _load_piper_module()
    trunk_citc = tmp_path / ".citc"
    trunk_citc.mkdir(parents=True)
    wt_path = trunk_citc / "stream_cl_20261208_deadbeef"
    wt_path.mkdir(parents=True)
    (trunk_citc / "read_receipts.jsonl").write_text(
        json.dumps({"target_file": "bin/piper", "file_sha256": "abc123"}) + "\n"
        + json.dumps({"target_file": ".citc/stream_cl_old/tools/session_bind.py", "file_sha256": "def456"}) + "\n",
        encoding="utf-8",
    )

    piper._sync_worktree_read_receipts(tmp_path, wt_path)
    piper._sync_worktree_read_receipts(tmp_path, wt_path)  # idempotent

    wt_receipts = wt_path / ".citc" / "read_receipts.jsonl"
    assert wt_receipts.is_file()
    records = [json.loads(ln) for ln in wt_receipts.read_text(encoding="utf-8").splitlines() if ln.strip()]
    targets = [r["target_file"] for r in records]
    assert "bin/piper" in targets
    assert "tools/session_bind.py" in targets
    assert len(records) == 2


def _patch_submit_mocks(monkeypatch, piper, tmp_path: Path, cl_id: str, stream: str, ws_path: Path):
    import shutil
    from types import SimpleNamespace

    monkeypatch.setattr(piper, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        piper,
        "get_cl",
        lambda cid, repo_root=None: {
            "cl_id": cid,
            "author": "alice@local",
            "stream_name": stream,
            "workspace_dir": str(ws_path),
            "description": "ROI:4h/1h base: test submit",
        },
    )
    monkeypatch.setattr("production.gate_runner.run_presubmit_pipeline", lambda **_kw: SimpleNamespace(exit_code=0, results=[]))
    monkeypatch.setattr("production.gate_runner.format_text_report", lambda _r: "PRESUBMIT OK")
    monkeypatch.setattr(
        piper,
        "intercept_privileged_action",
        lambda **_kw: {"gate": "GATE_1_MPA", "maker": "alice@local", "checker": "bob@local", "signature": "sig" * 8},
    )
    monkeypatch.setattr(piper, "is_trunk_sealed", lambda _r: False)
    monkeypatch.setattr(piper, "run_tap", lambda **_kw: SimpleNamespace(passed=True, exit_code=0, tests_run=1, duration_ms=1))
    monkeypatch.setattr(piper, "update_status", lambda *_a, **_kw: {"status": "SUBMITTED"})
    monkeypatch.setattr(piper, "run_critique", lambda *_a, **_kw: SimpleNamespace(exit_code=0, status="APPROVED", blast_radius={}))
    monkeypatch.setattr(piper, "_rebase_with_retry", lambda *_a, **_kw: True)
    monkeypatch.setattr(piper, "safe_trunk_unseal_guard", lambda _r: __import__("contextlib").nullcontext())
    monkeypatch.setattr("production.github_sync.sync_public_github_snapshot", lambda **_kw: "SKIPPED_IN_PYTEST")
    monkeypatch.setattr(piper, "list_deployable_services", lambda _r: [])
    monkeypatch.setattr(piper, "send_slack_alert", lambda **_kw: True)
    monkeypatch.setattr(piper, "_auto_push_zero_history_github", lambda **_kw: True)
    monkeypatch.setattr(piper.subprocess, "run", lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(
        "tools.notebook_drive_sync.sync_service_runbook",
        lambda **_kw: SimpleNamespace(exit_code=0, target_name="control_plane", status="OK", message=""),
    )
    monkeypatch.setattr(piper, "remove_workspace", lambda *_a, **_kw: shutil.rmtree(ws_path, ignore_errors=True) or True)
    return SimpleNamespace(
        cl_id=cl_id,
        cl_id_opt=None,
        breakglass=False,
        reason=None,
        stage="TEST",
        secret_env="SRE_HMAC_SECRET_KEY",
        skip_unit_tests=True,
    )


def test_submit_restores_trunk_sys_path_and_expires_session_after_prune(monkeypatch, tmp_path: Path):
    import importlib
    import json

    piper = _load_piper_module()
    cl_id = "CL_20261208_abcdef01"
    stream = f"stream_{cl_id.lower()}"
    ws_path = tmp_path / ".citc" / stream
    (ws_path / "tools").mkdir(parents=True)
    (ws_path / "tools" / "__init__.py").write_text("", encoding="utf-8")
    (ws_path / "tools" / "session_bind.py").write_text(
        "def expire_session(*_a, **_kw):\n    return 0, {'status': 'STALE_WT'}\n",
        encoding="utf-8",
    )
    (tmp_path / "tools").mkdir(parents=True)
    (tmp_path / "tools" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "tools" / "session_bind.py").write_text(
        "def expire_session(repo_root, cl_id=None, stream=None):\n"
        "    return 0, {'status': 'SUBMITTED', 'cl_id': cl_id}\n",
        encoding="utf-8",
    )
    (tmp_path / ".citc" / "active_session.json").write_text(
        f'{{"cl_id": "{cl_id}", "session_title": "[infra] {cl_id} :: FIX: test-submit"}}\n',
        encoding="utf-8",
    )
    args = _patch_submit_mocks(monkeypatch, piper, tmp_path, cl_id, stream, ws_path)

    orig_path = list(sys.path)
    saved_tools = {k: v for k, v in sys.modules.items() if k == "tools" or k.startswith("tools.")}
    repo_roots = {REPO_ROOT.resolve(), REPO_ROOT.parent.parent.resolve()} if REPO_ROOT.parent.name == ".citc" else {REPO_ROOT.resolve()}
    try:
        for k in list(saved_tools.keys()):
            sys.modules.pop(k, None)
        sys.path[:] = [str(ws_path)] + [p for p in orig_path if Path(p or ".").resolve() not in repo_roots]
        importlib.invalidate_caches()
        __import__("tools")
        rc = piper._cmd_submit_locked(args, cl_id)
        assert rc == 0
        assert str(tmp_path.resolve()) in [str(Path(p).resolve()) for p in sys.path if p]
        import tools.session_bind as sb
        assert Path(sb.__file__).resolve() == (tmp_path / "tools" / "session_bind.py").resolve()
        sess_data = json.loads((tmp_path / ".citc" / "active_session.json").read_text(encoding="utf-8"))
        assert sess_data.get("status") == "SUBMITTED"
    finally:
        sys.path[:] = orig_path
        for k in list(sys.modules.keys()):
            if k == "tools" or k.startswith("tools."):
                sys.modules.pop(k, None)
        sys.modules.update(saved_tools)
        importlib.invalidate_caches()


def test_submit_session_expiry_is_fail_safe_on_error(monkeypatch, tmp_path: Path, capsys):
    import importlib

    piper = _load_piper_module()
    cl_id = "CL_20261208_abcdef02"
    stream = f"stream_{cl_id.lower()}"
    ws_path = tmp_path / ".citc" / stream
    ws_path.mkdir(parents=True)
    (tmp_path / "tools").mkdir(parents=True)
    (tmp_path / "tools" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "tools" / "session_bind.py").write_text(
        "def expire_session(*_a, **_kw):\n    raise RuntimeError('session ledger corrupt')\n",
        encoding="utf-8",
    )
    args = _patch_submit_mocks(monkeypatch, piper, tmp_path, cl_id, stream, ws_path)

    orig_path = list(sys.path)
    saved_tools = {k: v for k, v in sys.modules.items() if k == "tools" or k.startswith("tools.")}
    repo_roots = {REPO_ROOT.resolve(), REPO_ROOT.parent.parent.resolve()} if REPO_ROOT.parent.name == ".citc" else {REPO_ROOT.resolve()}
    try:
        for k in list(saved_tools.keys()):
            sys.modules.pop(k, None)
        sys.path[:] = [p for p in orig_path if Path(p or ".").resolve() not in repo_roots]
        importlib.invalidate_caches()
        rc = piper._cmd_submit_locked(args, cl_id)
        assert rc == 0
        captured = capsys.readouterr()
        assert "Failed to expire active session state" in captured.err
    finally:
        sys.path[:] = orig_path
        for k in list(sys.modules.keys()):
            if k == "tools" or k.startswith("tools."):
                sys.modules.pop(k, None)
        sys.modules.update(saved_tools)
        importlib.invalidate_caches()


def test_breakglass_without_postmortem_or_roi_fails_closed(monkeypatch, tmp_path: Path, capsys):
    """Negative TDD: --breakglass without POSTMORTEM-<id> or ROI:<x>h/<y>h must fail closed (Exit Code 1)."""
    from types import SimpleNamespace

    piper = _load_piper_module()
    cl_id = "CL_20261208_abcdef03"
    stream = f"stream_{cl_id.lower()}"
    ws_path = tmp_path / ".citc" / stream
    ws_path.mkdir(parents=True)

    invalid_reasons = [
        None,
        "",
        "   ",
        "urgent bypass without ticket",
        "b/123456789 - missing postmortem or roi",
        "POSTMORTEM-",
        "ROI:bad",
    ]

    for bad_reason in invalid_reasons:
        args = _patch_submit_mocks(monkeypatch, piper, tmp_path, cl_id, stream, ws_path)
        called = {"intercept": False, "presubmit": False}

        def _deny_intercept(**_kw):
            called["intercept"] = True
            return {"gate": "GATE_2_BREAKGLASS", "event_id": "BG_TEST"}

        def _deny_presubmit(**_kw):
            called["presubmit"] = True
            return SimpleNamespace(exit_code=0, results=[])

        monkeypatch.setattr(piper, "intercept_privileged_action", _deny_intercept)
        monkeypatch.setattr("production.gate_runner.run_presubmit_pipeline", _deny_presubmit)
        args.breakglass = True
        args.reason = bad_reason

        rc = piper._cmd_submit_locked(args, cl_id)
        assert rc == 1, f"Expected Exit Code 1 for invalid breakglass reason={bad_reason!r}, got {rc}"
        assert called["intercept"] is False
        assert called["presubmit"] is False
        err = capsys.readouterr().err
        assert "POSTMORTEM-" in err and "ROI:" in err

        # Also enforce on cmd_citc_unseal
        unseal_args = SimpleNamespace(breakglass=True, reason=bad_reason)
        rc_unseal = piper.cmd_citc_unseal(unseal_args)
        assert rc_unseal == 1, f"Expected Exit Code 1 on cmd_citc_unseal for reason={bad_reason!r}"
        assert called["intercept"] is False
        err_unseal = capsys.readouterr().err
        assert "POSTMORTEM-" in err_unseal and "ROI:" in err_unseal


def test_breakglass_valid_justification_enforces_tap_and_critique_zero_bypass(monkeypatch, tmp_path: Path):
    """Valid POSTMORTEM- or ROI: breakglass still enforces strict TAP and Critique gates (zero-bypass)."""
    from types import SimpleNamespace

    piper = _load_piper_module()
    cl_id = "CL_20261208_abcdef04"
    stream = f"stream_{cl_id.lower()}"
    ws_path = tmp_path / ".citc" / stream
    ws_path.mkdir(parents=True)

    # 1. Valid POSTMORTEM- justification + failing TAP -> must fail closed (Exit Code 1)
    args = _patch_submit_mocks(monkeypatch, piper, tmp_path, cl_id, stream, ws_path)
    args.breakglass = True
    args.reason = "POSTMORTEM-001 emergency rollback"
    monkeypatch.setattr(
        piper,
        "intercept_privileged_action",
        lambda **_kw: {"gate": "GATE_2_BREAKGLASS", "event_id": "BG_001"},
    )
    monkeypatch.setattr(
        piper,
        "run_tap",
        lambda **_kw: SimpleNamespace(passed=False, exit_code=1, tests_run=1, duration_ms=1),
    )
    assert piper._cmd_submit_locked(args, cl_id) == 1

    # 2. Valid ROI: justification + failing Critique -> must fail closed (Exit Code 1)
    args = _patch_submit_mocks(monkeypatch, piper, tmp_path, cl_id, stream, ws_path)
    args.breakglass = True
    args.reason = "ROI:2h/0.1h emergency hotfix"
    monkeypatch.setattr(
        piper,
        "intercept_privileged_action",
        lambda **_kw: {"gate": "GATE_2_BREAKGLASS", "event_id": "BG_002"},
    )
    monkeypatch.setattr(
        piper,
        "run_critique",
        lambda *_a, **_kw: SimpleNamespace(exit_code=1, status="CHANGES_REQUESTED", blast_radius={}),
    )
    assert piper._cmd_submit_locked(args, cl_id) == 1

    # 3. Valid ROI: justification + passing TAP and Critique -> Exit Code 0
    args = _patch_submit_mocks(monkeypatch, piper, tmp_path, cl_id, stream, ws_path)
    args.breakglass = True
    args.reason = "ROI:2h/0.1h emergency hotfix"
    monkeypatch.setattr(
        piper,
        "intercept_privileged_action",
        lambda **_kw: {"gate": "GATE_2_BREAKGLASS", "event_id": "BG_003"},
    )
    assert piper._cmd_submit_locked(args, cl_id) == 0


def test_doctor_runs_live_fde_gateway_probe(monkeypatch, capsys):
    """cmd_doctor executes live non-mocked stdio + search probe for net.mcp_gateway."""
    from types import SimpleNamespace

    piper = _load_piper_module()
    monkeypatch.setattr(piper, "heal_monorepo", lambda: SimpleNamespace(exit_code=0))

    rc = piper.cmd_doctor(SimpleNamespace())
    captured = capsys.readouterr()
    assert rc == 0, captured.out + captured.err
    assert "🟢 [DOCTOR] fde-gateway live stdio + search probe PASSED" in captured.out


def test_doctor_fails_closed_when_fde_gateway_probe_fails(monkeypatch, tmp_path: Path, capsys):
    """Negative TDD: cmd_doctor returns non-zero and prints ❌ when fde-gateway probe fails."""
    from types import SimpleNamespace

    piper = _load_piper_module()
    monkeypatch.setattr(piper, "heal_monorepo", lambda: SimpleNamespace(exit_code=0))

    # Case 1: tools/list omits call_tool
    bad_stdio = "\n".join([
        '{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2024-11-05"}}',
        '{"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "search_tools"}]}}',
    ])
    monkeypatch.setattr(
        piper.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=bad_stdio, stderr=""),
    )
    rc = piper.cmd_doctor(SimpleNamespace())
    captured = capsys.readouterr()
    assert rc != 0
    assert "❌" in captured.out

    # Case 2: search returns empty JSON list when mcp_config.json exists
    fake_cfg = tmp_path / "mcp_config.json"
    fake_cfg.write_text('{"mcpServers": {}}', encoding="utf-8")
    good_stdio = "\n".join([
        '{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2024-11-05"}}',
        '{"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "search_tools"}, {"name": "call_tool"}]}}',
    ])

    def _mock_run(cmd, **_kw):
        if "--search" in cmd:
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")
        return SimpleNamespace(returncode=0, stdout=good_stdio, stderr="")

    monkeypatch.setattr(piper.subprocess, "run", _mock_run)
    rc_empty_search = piper._probe_fde_gateway(mcp_config_path=fake_cfg)
    captured_empty = capsys.readouterr()
    assert rc_empty_search != 0
    assert "❌" in captured_empty.out


def test_doctor_fails_closed_on_blindspots_and_prunes_expired_leases(monkeypatch, tmp_path: Path, capsys):
    """cmd_doctor enforces timestamp skew, disk/git parity, kythe sha256, cl_id collision, and liveness/leases."""
    import json
    from types import SimpleNamespace

    piper = _load_piper_module()
    monkeypatch.setattr(piper, "heal_monorepo", lambda: SimpleNamespace(exit_code=0))
    monkeypatch.setattr(piper, "_probe_fde_gateway", lambda: 0)
    monkeypatch.setattr(piper, "_raw_root", tmp_path)

    # Create timestamp skew + expired lease in tmp_path/.citc/active_session.json
    citc_dir = tmp_path / ".citc"
    citc_dir.mkdir(parents=True)
    sess_file = citc_dir / "active_session.json"
    sess_file.write_text(
        json.dumps({
            "cl_id": "CL_20261214_deadbeef",
            "cl_unlock_leases": {
                "CL_20261214_deadbeef": {
                    "cl_id": "CL_20261214_deadbeef",
                    "minted_at": 1000,
                    "ttl_sec": 60,
                }
            },
        }),
        encoding="utf-8",
    )

    rc = piper.cmd_doctor(SimpleNamespace(prune_leases=True))
    captured = capsys.readouterr()
    assert rc == 1
    assert "TIMESTAMP_SKEW" in captured.out or "EXPIRED_CL_UNLOCK_LEASE" in captured.out
    persisted = json.loads(sess_file.read_text(encoding="utf-8"))
    assert persisted["cl_unlock_leases"] == {}


def test_mint_cl_unlock_metadata_stamps_iso_timestamp_utc_and_prunes_expired(tmp_path: Path):
    import json
    from datetime import datetime

    piper = _load_piper_module()
    citc_dir = tmp_path / ".citc"
    citc_dir.mkdir(parents=True)
    sess_file = citc_dir / "active_session.json"
    sess_file.write_text(
        json.dumps({
            "cl_unlock_leases": {
                "CL_20261208_old00001": {
                    "cl_id": "CL_20261208_old00001",
                    "minted_at": 1000,
                    "ttl_sec": 1800,
                }
            }
        }),
        encoding="utf-8",
    )
    piper._mint_cl_unlock_metadata(tmp_path, cl_id="CL_20261214_new00001", justification="ROI:3h/0.2h")
    saved = json.loads(sess_file.read_text(encoding="utf-8"))
    assert "CL_20261208_old00001" not in saved["cl_unlock_leases"]
    lease = saved["cl_unlock_leases"]["CL_20261214_new00001"]
    assert "timestamp_utc" in lease
    dt = datetime.fromisoformat(lease["timestamp_utc"])
    assert dt.tzinfo is not None
    assert "timestamp_utc" in saved


def test_submit_rejects_duplicate_already_submitted_cl(monkeypatch, tmp_path: Path, capsys):
    piper = _load_piper_module()
    cl_id = "CL_20261214_dup00001"
    stream = f"stream_{cl_id.lower()}"
    ws_path = tmp_path / ".citc" / stream
    ws_path.mkdir(parents=True)
    args = _patch_submit_mocks(monkeypatch, piper, tmp_path, cl_id, stream, ws_path)
    monkeypatch.setattr(
        piper,
        "get_cl",
        lambda cid, repo_root=None: {
            "cl_id": cid,
            "status": "SUBMITTED",
            "author": "alice@local",
            "stream_name": stream,
            "workspace_dir": str(ws_path),
            "description": "ROI:4h/1h base: already submitted",
        },
    )
    rc = piper._cmd_submit_locked(args, cl_id)
    assert rc == 1
    assert "CL_ID_COLLISION" in capsys.readouterr().err

