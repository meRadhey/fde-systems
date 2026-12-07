#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""TDD & negative tests for bin/piper cmd_monarchy auto-lock (session bind + ROI:4h/1h + worktree lock)."""

from __future__ import annotations

import importlib.util
from importlib.machinery import SourceFileLoader
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

from base.cl import create_cl
from base.locks import file_lock
from tools.session_bind import validate_session_title


def _load_piper(piper_path: Path):
    loader = SourceFileLoader("piper_cli_autolock_test", str(piper_path))
    spec = importlib.util.spec_from_loader("piper_cli_autolock_test", loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_git_repo(repo_root: Path) -> None:
    subprocess.run(["git", "init", "-b", "master"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@google.com"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_root, check=True, capture_output=True)
    svc = repo_root / "services" / "vqlake"
    svc.mkdir(parents=True, exist_ok=True)
    (svc / "ledger.py").write_text("def ok() -> int:\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_root, check=True, capture_output=True)


def _fake_monarchy_receipt() -> SimpleNamespace:
    scout = SimpleNamespace(
        target_file="services/vqlake/ledger.py",
        target_service="services/vqlake",
        cl_findings=[],
        forensic_findings=[],
        config_findings=[],
        dapper_trace=None,
    )
    return SimpleNamespace(
        passed=True,
        exit_code=0,
        scout=scout,
        to_dict=lambda: {"passed": True, "exit_code": 0, "target_service": "services/vqlake"},
    )


def test_cmd_monarchy_auto_binds_session_mints_roi_and_locks_worktree(monkeypatch, tmp_path: Path, capsys):
    _init_git_repo(tmp_path)
    piper_bin = Path(__file__).resolve().parents[1] / "bin" / "piper"
    piper = _load_piper(piper_bin)
    monkeypatch.setattr(piper, "REPO_ROOT", tmp_path)

    captured_roots: list[Path] = []
    lock_held_during_run: list[bool] = []

    def fake_run_monarchy(*, intent, repo_root, dry_run=False, run_full_presubmit=False, trace_file=None):
        captured_roots.append(Path(repo_root))
        sess = json.loads((tmp_path / ".citc" / "active_session.json").read_text(encoding="utf-8"))
        cid = sess["cl_id"]
        lock_file = tmp_path / ".citc" / "locks" / f"stream_{cid.lower()}.lock"
        try:
            with file_lock(str(lock_file), blocking=False):
                lock_held_during_run.append(False)
        except BlockingIOError:
            lock_held_during_run.append(True)
        return _fake_monarchy_receipt()

    monkeypatch.setattr(piper, "run_monarchy", fake_run_monarchy)

    args = SimpleNamespace(
        intent="vqlake ledger check",
        dry_run=True,
        full_presubmit=False,
        trace_file=None,
        schema_check=False,
        json=True,
        cl_id=None,
    )
    rc = piper.cmd_monarchy(args)
    assert rc == 0

    sess = json.loads((tmp_path / ".citc" / "active_session.json").read_text(encoding="utf-8"))
    cl_id = sess["cl_id"]
    assert cl_id.startswith("CL_")
    assert validate_session_title(sess["session_title"])
    assert sess["unlock_metadata"] == "ROI:4h/1h"
    assert sess["cl_unlock_leases"][cl_id]["unlock_metadata"] == "ROI:4h/1h"

    expected_wt = (tmp_path / ".citc" / f"stream_{cl_id.lower()}").resolve()
    assert expected_wt.is_dir()
    assert captured_roots == [expected_wt]
    assert lock_held_during_run == [True]

    out = json.loads(capsys.readouterr().out)
    assert out["cl_id"] == cl_id
    assert out["unlock_metadata"] == "ROI:4h/1h"
    assert out["stream_name"] == f"stream_{cl_id.lower()}"
    assert Path(out["worktree_dir"]).resolve() == expected_wt


def test_cmd_monarchy_uses_existing_cl_and_releases_lock_after_exit(monkeypatch, tmp_path: Path):
    _init_git_repo(tmp_path)
    meta = create_cl(description="vqlake: existing test cl", repo_root=tmp_path)
    cl_id = meta["cl_id"]

    piper_bin = Path(__file__).resolve().parents[1] / "bin" / "piper"
    piper = _load_piper(piper_bin)
    monkeypatch.setattr(piper, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(piper, "run_monarchy", lambda **_kw: _fake_monarchy_receipt())

    args = SimpleNamespace(
        intent="vqlake ledger check",
        dry_run=True,
        full_presubmit=False,
        trace_file=None,
        schema_check=False,
        json=False,
        cl_id=cl_id,
    )
    rc = piper.cmd_monarchy(args)
    assert rc == 0

    lock_file = tmp_path / ".citc" / "locks" / f"stream_{cl_id.lower()}.lock"
    assert lock_file.exists()
    with file_lock(str(lock_file), blocking=False):
        pass


def test_cmd_monarchy_blocks_on_worktree_lock_contention(monkeypatch, tmp_path: Path):
    _init_git_repo(tmp_path)
    meta = create_cl(description="vqlake: lock contention cl", repo_root=tmp_path)
    cl_id = meta["cl_id"]

    piper_bin = Path(__file__).resolve().parents[1] / "bin" / "piper"
    piper = _load_piper(piper_bin)
    monkeypatch.setattr(piper, "REPO_ROOT", tmp_path)

    called = False

    def fail_if_called(**_kw):
        nonlocal called
        called = True
        return _fake_monarchy_receipt()

    monkeypatch.setattr(piper, "run_monarchy", fail_if_called)

    lock_file = tmp_path / ".citc" / "locks" / f"stream_{cl_id.lower()}.lock"
    args = SimpleNamespace(
        intent="vqlake ledger check",
        dry_run=True,
        full_presubmit=False,
        trace_file=None,
        schema_check=False,
        json=True,
        cl_id=cl_id,
    )
    with file_lock(str(lock_file), blocking=False):
        rc = piper.cmd_monarchy(args)

    assert rc == 1
    assert called is False


def test_cmd_monarchy_fails_closed_when_session_bind_fails(monkeypatch, tmp_path: Path):
    _init_git_repo(tmp_path)
    meta = create_cl(description="vqlake: bad bind cl", repo_root=tmp_path)
    cl_id = meta["cl_id"]

    piper_bin = Path(__file__).resolve().parents[1] / "bin" / "piper"
    piper = _load_piper(piper_bin)
    monkeypatch.setattr(piper, "REPO_ROOT", tmp_path)
    monkeypatch.setattr("tools.session_bind.bind_session", lambda **_kw: (1, "ERROR: bind rejected"))

    called = False

    def fail_if_called(**_kw):
        nonlocal called
        called = True
        return _fake_monarchy_receipt()

    monkeypatch.setattr(piper, "run_monarchy", fail_if_called)

    args = SimpleNamespace(
        intent="vqlake ledger check",
        dry_run=True,
        full_presubmit=False,
        trace_file=None,
        schema_check=False,
        json=False,
        cl_id=cl_id,
    )
    rc = piper.cmd_monarchy(args)
    assert rc == 1
    assert called is False
    assert not (tmp_path / ".citc" / "active_session.json").exists()


def test_cmd_cl_new_mints_cl_unlock_leases(monkeypatch, tmp_path: Path):
    _init_git_repo(tmp_path)
    piper_bin = Path(__file__).resolve().parents[1] / "bin" / "piper"
    piper = _load_piper(piper_bin)
    monkeypatch.setattr(piper, "REPO_ROOT", tmp_path)

    desc = "ROI:4h/1h base: mint cl_unlock_leases in cmd_cl_new"
    rc = piper.cmd_cl_new(SimpleNamespace(description=desc, worktree=True))
    assert rc == 0

    sess = json.loads((tmp_path / ".citc" / "active_session.json").read_text(encoding="utf-8"))
    cl_id = sess["cl_id"]
    assert cl_id.startswith("CL_")
    assert validate_session_title(sess["session_title"])
    assert sess["description"] == desc
    assert sess["unlock_metadata"] == desc
    assert "cl_unlock_leases" in sess and cl_id in sess["cl_unlock_leases"]
    lease = sess["cl_unlock_leases"][cl_id]
    assert lease["cl_id"] == cl_id
    assert lease["unlock_metadata"] == desc
    assert lease["description"] == desc
    assert lease["ttl_sec"] == 1800
    assert "bin/piper" in lease["allowed_paths"]


def test_cmd_cl_new_mints_cl_unlock_leases_even_if_bind_fails(monkeypatch, tmp_path: Path):
    _init_git_repo(tmp_path)
    piper_bin = Path(__file__).resolve().parents[1] / "bin" / "piper"
    piper = _load_piper(piper_bin)
    monkeypatch.setattr(piper, "REPO_ROOT", tmp_path)

    def boom(**_kw):
        raise RuntimeError("bind failed")

    monkeypatch.setattr("tools.session_bind.bind_session", boom)

    desc = "ROI:4h/1h base: mint lease without worktree"
    rc = piper.cmd_cl_new(SimpleNamespace(description=desc, worktree=False))
    assert rc == 0

    sess = json.loads((tmp_path / ".citc" / "active_session.json").read_text(encoding="utf-8"))
    cl_id = sess["cl_id"]
    assert cl_id.startswith("CL_")
    assert sess["description"] == desc
    assert sess["unlock_metadata"] == desc
    assert cl_id in sess["cl_unlock_leases"]
    assert sess["cl_unlock_leases"][cl_id]["unlock_metadata"] == desc

