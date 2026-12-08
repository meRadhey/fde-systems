#!/usr/bin/env python3
"""TDD & negative test harness for bin/piper submit -> git push + rapid canary replica."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace


def _load_piper():
    from importlib.machinery import SourceFileLoader
    loader = SourceFileLoader("piper_cli", str(Path(__file__).resolve().parents[1] / "bin" / "piper"))
    spec = importlib.util.spec_from_loader("piper_cli", loader)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_push_and_canary_positive(monkeypatch, tmp_path: Path):
    piper = _load_piper()
    calls = []

    def _mock_run(cmd, **_kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(piper.subprocess, "run", _mock_run)
    monkeypatch.setattr(
        "production.rapid.run_canary_pipeline",
        lambda svc, repo_root=None: SimpleNamespace(passed=True, action_taken="PROMOTED_TO_PRODUCTION"),
    )

    rc = piper._run_push_and_canary(tmp_path, "vqlake", tmp_path)
    assert rc == 0
    assert calls[0][:3] == ["git", "push", "public"]


def test_push_failure_blocks_canary_negative(monkeypatch, tmp_path: Path):
    piper = _load_piper()
    canary_called = False

    def _mock_run(_cmd, **_kw):
        return SimpleNamespace(returncode=1, stdout="", stderr="rejected")

    def _mock_canary(*_a, **_kw):
        nonlocal canary_called
        canary_called = True
        return SimpleNamespace(passed=True, action_taken="PROMOTED_TO_PRODUCTION")

    monkeypatch.setattr(piper.subprocess, "run", _mock_run)
    monkeypatch.setattr("production.rapid.run_canary_pipeline", _mock_canary)

    rc = piper._run_push_and_canary(tmp_path, "vqlake", tmp_path)
    assert rc == 1
    assert canary_called is False


def test_canary_failure_rolls_back_negative(monkeypatch, tmp_path: Path):
    piper = _load_piper()

    monkeypatch.setattr(
        piper.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
    )
    monkeypatch.setattr(
        "production.rapid.run_canary_pipeline",
        lambda svc, repo_root=None: SimpleNamespace(passed=False, action_taken="ROLLED_BACK"),
    )

    rc = piper._run_push_and_canary(tmp_path, "vqlake", tmp_path)
    assert rc == 1
