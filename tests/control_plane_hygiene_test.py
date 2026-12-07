"""Scoped unit tests for Control-Plane Hygiene Gaps A, B, C, and D."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def test_gap_a_blocking_lock_serializes(tmp_path: Path) -> None:
    from base.locks import file_lock

    lock_file = str(tmp_path / "submit.lock")
    events: list[str] = []

    def worker(idx: int) -> None:
        with file_lock(lock_file, blocking=True):
            events.append(f"enter_{idx}")
            time.sleep(0.05)
            events.append(f"exit_{idx}")

    t1 = threading.Thread(target=worker, args=(1,))
    t2 = threading.Thread(target=worker, args=(2,))
    t1.start()
    time.sleep(0.01)
    t2.start()
    t1.join()
    t2.join()

    assert events in (
        ["enter_1", "exit_1", "enter_2", "exit_2"],
        ["enter_2", "exit_2", "enter_1", "exit_1"],
    )


def test_gap_a_rebase_with_retry(tmp_path: Path) -> None:
    import importlib.machinery
    import importlib.util

    piper_path = REPO_ROOT / "bin" / "piper"
    loader = importlib.machinery.SourceFileLoader("piper_cli", str(piper_path))
    spec = importlib.util.spec_from_loader("piper_cli", loader)
    assert spec is not None
    piper_mod = importlib.util.module_from_spec(spec)
    loader.exec_module(piper_mod)

    calls: list[list[str]] = []

    def fake_run(cmd, cwd=None, capture_output=False, text=False, check=False):
        calls.append(cmd)
        if cmd == ["git", "rebase", "master"]:
            rebase_count = sum(1 for c in calls if c == ["git", "rebase", "master"])
            rc = 1 if rebase_count < 3 else 0
            return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="conflict" if rc else "")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with mock.patch("subprocess.run", side_effect=fake_run):
        assert piper_mod._rebase_with_retry(tmp_path, max_attempts=3) is True

    assert calls.count(["git", "rebase", "master"]) == 3
    assert calls.count(["git", "rebase", "--abort"]) == 2


def test_gap_b_suppresses_slack_under_pytest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from production import tool_proxy

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/control_plane_hygiene_test.py::test_gap_b")
    with mock.patch.object(tool_proxy, "send_slack_alert") as mock_slack:
        receipt = tool_proxy.intercept_privileged_action(
            action="submit",
            actor="sre@google.com",
            cl_id="CL_20261206_00000001",
            breakglass=True,
            reason="Emergency test",
            repo_root=tmp_path,
        )
    mock_slack.assert_not_called()
    assert receipt["gate"] == "GATE_2_BREAKGLASS"
    suppressed = tmp_path / ".citc" / "suppressed_slack_alerts.jsonl"
    assert suppressed.is_file()
    data = json.loads(suppressed.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert data["channel"] == "#meta-scuba-ui-watchdog"
    assert data["alert_type"] == "BREAKGLASS_AUDIT"


def test_gap_c_session_bind_warm_fast_path_under_200ms(tmp_path: Path, monkeypatch) -> None:
    for k in ("FDE_CL_ID", "FDE_SERVICE", "FDE_CHANGE_TYPE", "FDE_SLUG", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(k, raising=False)
    from tools import session_bind

    import os
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    # Initialize a minimal git repo with one commit
    subprocess.run(["git", "init"], cwd=tmp_path, env=clean_env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@google.com"], cwd=tmp_path, env=clean_env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, env=clean_env, check=True, capture_output=True)
    (tmp_path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, env=clean_env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "init"], cwd=tmp_path, env=clean_env, check=True, capture_output=True)

    # Cold bind
    code, title = session_bind.bind_session(
        repo_root=tmp_path,
        cl_id="CL_20261206_12345678",
        service="infra",
        change_type="FEAT",
        slug="fast-path-test",
    )
    assert code == 0

    # Warm bind (no overrides, same git_sha)
    t0 = time.perf_counter()
    code2, title2 = session_bind.bind_session(repo_root=tmp_path)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert code2 == 0
    assert title2 == title
    assert elapsed_ms < 200.0, f"Warm bind took {elapsed_ms:.2f}ms (>= 200ms)"


def test_gap_d_trigger_fde_healer_thin_dispatcher(tmp_path: Path) -> None:
    from production import remote_trigger_service

    dispatched_cmds: list[list[str]] = []

    def fake_run(cmd, cwd=None, capture_output=False, text=False, check=False):
        dispatched_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="HEALED OK", stderr="")

    payload = {
        "actions": [{"action_id": "trigger_fde_healer", "value": "{}"}],
        "channel": {"id": "C123"},
        "message": {"ts": "1700000000.000100"},
        "intent": "heal infra",
    }
    from datetime import datetime, timezone
    with mock.patch("subprocess.run", side_effect=fake_run):
        status, body = remote_trigger_service.route_slack_action(
            payload,
            raw_body=b"{}",
            now_utc=datetime.now(timezone.utc),
            repo_root=tmp_path,
        )

    assert status == 0
    assert body["status"] == "HEALED"
    assert len(dispatched_cmds) == 1
    assert "headless_healer.py" in dispatched_cmds[0][1]
