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


def test_prr_exit_1_emits_slack_watchdog_alert_and_runs_healer(monkeypatch, tmp_path: Path):
    from types import SimpleNamespace

    piper = _load_piper_module()
    monkeypatch.setattr(piper, "REPO_ROOT", tmp_path)
    healed_roots: list[Path] = []
    alerts: list[dict] = []

    def _fake_heal(repo_root=None, **_kw):
        healed_roots.append(Path(repo_root))
        return SimpleNamespace(success=True, exit_code=0, reason="ok")

    def _fake_alert(**kwargs):
        alerts.append(kwargs)
        return True

    monkeypatch.setattr(piper, "heal_monorepo", _fake_heal)
    monkeypatch.setattr(piper, "send_slack_alert", _fake_alert)

    # Case 1: missing service directory -> Exit 1 + healer + Slack watchdog alert
    rc_missing_dir = piper.cmd_prr(SimpleNamespace(service="ghost_svc"))
    assert rc_missing_dir == 1
    assert len(healed_roots) == 1
    assert len(alerts) == 1
    assert alerts[0]["severity"] == "CRITICAL"
    assert "ghost_svc" in alerts[0]["title"] or "ghost_svc" in alerts[0]["message"]

    # Case 2: existing service dir missing required artifacts -> Exit 1 + healer + Slack watchdog alert
    svc_dir = tmp_path / "services" / "alpha_svc"
    svc_dir.mkdir(parents=True)
    rc_missing_files = piper.cmd_prr(SimpleNamespace(service="alpha_svc"))
    assert rc_missing_files == 1
    assert len(healed_roots) == 2
    assert len(alerts) == 2
    assert alerts[1]["severity"] == "CRITICAL"
    assert "alpha_svc" in alerts[1]["title"] or "alpha_svc" in alerts[1]["message"]

    # Case 3: all 7 SRE artifacts present -> Exit 0, no additional healer/alert
    for fname in ("slo.json", "OWNERS", "BUILD.bazel", "AGENTS.md", "GEMINI.md", "CONTEXT.md", "alpha_svc_test.py"):
        (svc_dir / fname).write_text("# ok\n", encoding="utf-8")
    rc_ok = piper.cmd_prr(SimpleNamespace(service="alpha_svc"))
    assert rc_ok == 0
    assert len(healed_roots) == 2
    assert len(alerts) == 2


def test_dirt_exit_1_emits_slack_watchdog_alert_and_runs_healer(monkeypatch, tmp_path: Path):
    from types import SimpleNamespace

    piper = _load_piper_module()
    monkeypatch.setattr(piper, "REPO_ROOT", tmp_path)
    healed_roots: list[Path] = []
    alerts: list[dict] = []

    monkeypatch.setattr(
        piper,
        "heal_monorepo",
        lambda repo_root=None, **_kw: healed_roots.append(Path(repo_root)) or SimpleNamespace(success=True, exit_code=0, reason="ok"),
    )
    monkeypatch.setattr(piper, "send_slack_alert", lambda **kwargs: alerts.append(kwargs) or True)

    # Case 1: missing service test target -> Exit 1 + healer + Slack watchdog alert
    rc_fail = piper.cmd_dirt(SimpleNamespace(service="beta_svc"))
    assert rc_fail == 1
    assert len(healed_roots) == 1
    assert len(alerts) == 1
    assert alerts[0]["severity"] == "CRITICAL"
    assert "beta_svc" in alerts[0]["title"] or "beta_svc" in alerts[0]["message"]

    # Case 2: test file present -> Exit 0, no extra healer/alert
    svc_dir = tmp_path / "services" / "beta_svc"
    svc_dir.mkdir(parents=True)
    (svc_dir / "beta_svc_test.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    rc_ok = piper.cmd_dirt(SimpleNamespace(service="beta_svc"))
    assert rc_ok == 0
    assert len(healed_roots) == 1
    assert len(alerts) == 1


def test_prr_and_dirt_exit_1_safe_under_disable_socket_with_slack_token(monkeypatch, tmp_path: Path):
    from types import SimpleNamespace

    piper = _load_piper_module()
    monkeypatch.setattr(piper, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        piper,
        "heal_monorepo",
        lambda **_kw: SimpleNamespace(success=False, exit_code=1, reason="offline"),
    )
    # Force token presence so send_slack_alert actually attempts socket I/O under --disable-socket
    monkeypatch.setenv("SLACK_BOT_TOKEN", "offline-test-token")
    monkeypatch.delenv("META_SCUBA_SLACK_BOT_TOKEN", raising=False)

    assert piper.cmd_prr(SimpleNamespace(service="offline_svc")) == 1
    assert piper.cmd_dirt(SimpleNamespace(service="offline_svc")) == 1

    # Also ensure an unexpected exception from send_slack_alert is fail-safe and still returns 1
    def _boom(**_kw):
        raise RuntimeError("slack transport exploded")

    monkeypatch.setattr(piper, "send_slack_alert", _boom)
    assert piper.cmd_prr(SimpleNamespace(service="offline_svc")) == 1
    assert piper.cmd_dirt(SimpleNamespace(service="offline_svc")) == 1
