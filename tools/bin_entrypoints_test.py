#!/usr/bin/env python3
"""Hermetic unit and negative fail-closed tests for bin/ CLI entrypoints."""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_bin_module(name: str, rel_path: str) -> ModuleType:
    loader = SourceFileLoader(name, str(REPO_ROOT / rel_path))
    mod = ModuleType(name)
    mod.__file__ = str(REPO_ROOT / rel_path)
    loader.exec_module(mod)
    return mod


def test_portfolio_pulse_resolves_channel_from_config_and_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_bin_module("bin_portfolio_pulse", "bin/portfolio-pulse")
    agents_dir = tmp_path / ".agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "slack_config.json").write_text(
        json.dumps({"channel_ids": {"portfolio": "C0PORTFOLIO9"}}),
        encoding="utf-8",
    )

    monkeypatch.delenv("PORTFOLIO_SLACK_CHANNEL_ID", raising=False)
    monkeypatch.delenv("PORTFOLIO_SLACK_CHANNEL", raising=False)

    fake_engine_ok = SimpleNamespace(
        run_autonomous_pulse_pipeline=lambda: {
            "slack_ok": True,
            "slack_msg": "dispatched",
            "regime": "BULL",
            "pillars_synced": 4,
        }
    )
    with patch.object(mod, "IndMoneySyncEngine", return_value=fake_engine_ok):
        rc = mod.main(["--repo-root", str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "C0PORTFOLIO9" in out

    # Drift/delivery failure -> Exit 1
    fake_engine_fail = SimpleNamespace(
        run_autonomous_pulse_pipeline=lambda: {
            "slack_ok": False,
            "slack_msg": "delivery failed",
            "regime": "NEUTRAL",
            "pillars_synced": 3,
        }
    )
    with patch.object(mod, "IndMoneySyncEngine", return_value=fake_engine_fail):
        rc = mod.main(["--repo-root", str(tmp_path)])
    assert rc == 1

    # Corrupt routing config -> fail-closed Exit 2
    (agents_dir / "slack_config.json").write_text("{corrupt_json", encoding="utf-8")
    assert mod.main(["--repo-root", str(tmp_path)]) == 2

    # Missing routing config under strict mode -> fail-closed Exit 2
    (agents_dir / "slack_config.json").unlink()
    with patch("net.slack_routing.get_secret", return_value=""):
        assert mod.main(["--repo-root", str(tmp_path), "--require-routing-config"]) == 2


def test_store_fred_key_posix_exit_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_bin_module("bin_store_fred_key", "bin/store-fred-key")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setenv("USER", "sre-test")

    # Empty input -> Exit 1 (validation error)
    monkeypatch.setattr(sys.stdin, "readline", lambda: "   \n")
    assert mod.main() == 1

    # Valid key + security exit 0 -> Exit 0
    monkeypatch.setattr(sys.stdin, "readline", lambda: "fred-secret-123\n")
    with patch.object(mod.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run_mock:
        assert mod.main() == 0
        assert run_mock.call_args.kwargs["timeout"] == 10

    # Keychain failure -> Exit 2 (fatal)
    with patch.object(mod.subprocess, "run", return_value=SimpleNamespace(returncode=1)):
        assert mod.main() == 2

    # Keychain timeout -> Exit 2 (fatal)
    with patch.object(
        mod.subprocess,
        "run",
        side_effect=subprocess.TimeoutExpired(cmd=["security"], timeout=10),
    ):
        assert mod.main() == 2


def test_store_portfolio_slack_token_posix_exit_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_bin_module("bin_store_portfolio_slack_token", "bin/store-portfolio-slack-token")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setenv("USER", "sre-test")

    # Empty input -> Exit 1
    monkeypatch.setattr(sys.stdin, "readline", lambda: "\n")
    assert mod.main([]) == 1

    # Webhook URL -> Exit 0 and stores PORTFOLIO_SLACK_WEBHOOK_URL
    monkeypatch.setattr(sys.stdin, "readline", lambda: "https://hooks.slack.com/services/T/B/X\n")
    with patch.object(mod.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run_mock:
        assert mod.main([]) == 0
        cmd = run_mock.call_args[0][0]
        assert "PORTFOLIO_SLACK_WEBHOOK_URL" in cmd
        assert run_mock.call_args.kwargs["timeout"] == 10

    # Channel ID mode -> stores PORTFOLIO_SLACK_CHANNEL_ID
    monkeypatch.setattr(sys.stdin, "readline", lambda: "C0TESTPORT9\n")
    with patch.object(mod.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run_mock:
        assert mod.main(["--kind", "channel"]) == 0
        cmd = run_mock.call_args[0][0]
        assert "PORTFOLIO_SLACK_CHANNEL_ID" in cmd

    # Invalid channel ID in channel mode -> Exit 1
    monkeypatch.setattr(sys.stdin, "readline", lambda: "bad channel\n")
    assert mod.main(["--kind", "channel"]) == 1

    # Keychain failure -> Exit 2 (fatal)
    monkeypatch.setattr(sys.stdin, "readline", lambda: "dummy-bot-token\n")
    with patch.object(mod.subprocess, "run", side_effect=OSError("security missing")):
        assert mod.main([]) == 2
