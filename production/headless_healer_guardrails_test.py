#!/usr/bin/env python3
"""Scoped unit tests for production/headless_healer.py 5 zero-silence guardrails."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import PRESUBMIT
from production import headless_healer


def _make_spy_transport():
    calls = []

    def _transport(req, timeout):
        body = json.loads(req.data.decode("utf-8"))
        calls.append({"url": req.full_url, "body": body})
        return 200, json.dumps({"ok": True, "ts": "1700000000.000100"})

    return calls, _transport


def _make_isolated_worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "stream_cl_20261206_deadbeef"
    wt.mkdir(parents=True, exist_ok=True)
    # Worktree has a .git file (not directory)
    (wt / ".git").write_text("gitdir: /tmp/fake/.git/worktrees/wt\n", encoding="utf-8")
    (wt / ".citc").mkdir(exist_ok=True)
    (wt / ".citc" / "active_session.json").write_text(
        json.dumps({"cl_id": "CL_20261206_deadbeef"}), encoding="utf-8"
    )
    return wt


def test_1_no_self_lobotomy_guard_blocks_and_shouts(tmp_path: Path) -> None:
    wt = _make_isolated_worktree(tmp_path)
    calls, transport = _make_spy_transport()

    with pytest.raises(PermissionError, match="HEALER_SELF_EDIT_BLOCKED"):
        headless_healer.assert_no_self_lobotomy(
            ["production/headless_healer.py"],
            repo_root=wt,
            thread_ts="1700000000.123456",
            alert_transport=transport,
        )

    assert len(calls) == 1
    payload = calls[0]["body"]
    assert payload["thread_ts"] == "1700000000.123456"
    assert "HEALER_SELF_EDIT_BLOCKED" in json.dumps(payload)


def test_2_immutable_trunk_assertion_blocks_master_and_shouts(tmp_path: Path) -> None:
    trunk = tmp_path / "FDE-Systems"
    trunk.mkdir(parents=True, exist_ok=True)
    (trunk / ".git").mkdir()  # Trunk has .git directory
    calls, transport = _make_spy_transport()

    with patch.object(headless_healer, "run_cmd", return_value=(0, "master", "")):
        with pytest.raises(PermissionError, match="HEALER_TRUNK_MUTATION_BLOCKED"):
            headless_healer.assert_isolated_worktree(
                repo_root=trunk,
                thread_ts="1700000000.999999",
                alert_transport=transport,
            )

    assert len(calls) == 1
    payload = calls[0]["body"]
    assert payload["thread_ts"] == "1700000000.999999"
    assert "HEALER_TRUNK_MUTATION_BLOCKED" in json.dumps(payload)


def test_3_zero_silence_crash_wrapper_shouts_and_fallbacks(tmp_path: Path) -> None:
    wt = _make_isolated_worktree(tmp_path)
    calls, transport = _make_spy_transport()

    with patch.object(headless_healer, "_main_inner", side_effect=RuntimeError("boom_unhandled")):
        rc = headless_healer.main(["--repo-root", str(wt)], alert_transport=transport)

    assert rc == 1
    assert len(calls) == 1
    dumped = json.dumps(calls[0]["body"])
    assert "HEALER_CRASH" in dumped
    assert "boom_unhandled" in dumped
    assert "python3 -m production.headless_healer" in dumped

    # Also verify fallback to .citc/healer_crash_audit.jsonl when Slack fails
    def _failing_transport(req, timeout):
        raise ConnectionError("slack_network_down")

    with patch.object(headless_healer, "_main_inner", side_effect=RuntimeError("boom_offline")):
        rc2 = headless_healer.main(["--repo-root", str(wt)], alert_transport=_failing_transport)

    assert rc2 == 1
    audit_file = wt / ".citc" / "healer_crash_audit.jsonl"
    assert audit_file.is_file()
    lines = audit_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) >= 1
    parsed = [json.loads(l) for l in lines]
    assert all(r["severity"] == "CRITICAL" for r in parsed)
    assert any("HEALER_CRASH" in r["title"] for r in parsed)


def test_4_circuit_breaker_quarantines_on_2nd_failure_and_blocks_3rd(tmp_path: Path) -> None:
    wt = _make_isolated_worktree(tmp_path)
    calls, transport = _make_spy_transport()

    # 1st failure -> OPEN
    res1 = headless_healer._record_circuit_breaker_failure(
        wt, tb_str="err1", manual_cmd="cmd1", alert_transport=transport
    )
    assert res1["state"] == "OPEN"
    assert res1["consecutive_failures"] == 1
    assert len(calls) == 0

    # 2nd failure -> QUARANTINED + Slack shout
    res2 = headless_healer._record_circuit_breaker_failure(
        wt, tb_str="err2", manual_cmd="cmd2", alert_transport=transport
    )
    assert res2["state"] == "QUARANTINED"
    assert res2["consecutive_failures"] == 2
    assert len(calls) == 1
    assert "HEALER_QUARANTINED (MAX_RETRIES=2)" in json.dumps(calls[0]["body"])

    # 3rd run -> blocked immediately before heal_monorepo
    with patch.object(headless_healer, "heal_monorepo") as mock_heal:
        rc = headless_healer._main_inner(["--repo-root", str(wt)], alert_transport=transport)
    assert rc == 1
    mock_heal.assert_not_called()


def test_5_presubmit_lock_triggers_outage_e2e_when_healer_touched(tmp_path: Path) -> None:
    (tmp_path / "production").mkdir(parents=True, exist_ok=True)
    (tmp_path / "production" / "outage_e2e_test.py").write_text("def test_ok(): pass\n", encoding="utf-8")

    def _fake_run(cmd, cwd=None, capture_output=True, text=True):
        if cmd[:2] == ["git", "diff"]:
            return SimpleNamespace(returncode=0, stdout="production/headless_healer.py\n", stderr="")
        if "outage_e2e_test.py" in " ".join(cmd):
            return SimpleNamespace(returncode=1, stdout="1 failed", stderr="e2e_boom")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch.object(PRESUBMIT.subprocess, "run", side_effect=_fake_run):
        errs = PRESUBMIT.CheckHeadlessHealerLock(str(tmp_path))

    assert len(errs) == 1
    assert "HEALER_PRESUBMIT_LOCK_FAIL" in errs[0]
