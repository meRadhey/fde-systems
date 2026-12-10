# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Hermetic 0/1 unit tests for production.post_boot_watchdog."""

from __future__ import annotations

from pathlib import Path
import plistlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from production.post_boot_watchdog import (
    MAX_RETRIES,
    check_tailscale,
    main,
    run_post_boot_watchdog,
)


def _proc(returncode: int, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_all_checks_pass_returns_zero(tmp_path: Path) -> None:
    """When DisplayLink, Tailscale, and SSH port 22 all pass, exit 0 with no alert/healer."""
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        commands.append(cmd)
        if cmd[:2] == ["pgrep", "-x"]:
            return _proc(0, stdout="1234\n")
        if cmd[:3] == ["tailscale", "status", "--peers=false"]:
            return _proc(0, stdout="100.64.0.1 mini-node macOS -\n")
        raise AssertionError(f"Unexpected command: {cmd}")

    fake_conn = MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.__exit__.return_value = False
    sock_factory = MagicMock(return_value=fake_conn)
    alert_mock = MagicMock()
    healer_mock = MagicMock()

    exit_code, receipt = run_post_boot_watchdog(
        repo_root=tmp_path,
        cmd_runner=fake_run,
        socket_factory=sock_factory,
        alert_sender=alert_mock,
        healer_runner=healer_mock,
        revive_wait_seconds=0.0,
    )

    assert exit_code == 0
    assert receipt.exit_code == 0
    assert receipt.failures == []
    assert [c.name for c in receipt.checks] == ["displaylink", "tailscale", "termius_ssh"]
    assert all(c.ok for c in receipt.checks)
    assert alert_mock.call_count == 0
    assert healer_mock.call_count == 0
    sock_factory.assert_called_once_with(("127.0.0.1", 22), timeout=2.0)
    assert ["pgrep", "-x", "DisplayLinkUserAgent"] in commands
    assert ["tailscale", "status", "--peers=false"] in commands


def test_displaylink_down_auto_revived_returns_zero(tmp_path: Path) -> None:
    """When DisplayLinkUserAgent is down initially, open -a revives it and exits 0."""
    pgrep_calls = 0
    open_calls = 0

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal pgrep_calls, open_calls
        if cmd == ["pgrep", "-x", "DisplayLinkUserAgent"]:
            pgrep_calls += 1
            return _proc(1) if pgrep_calls == 1 else _proc(0, stdout="4321\n")
        if cmd == ["open", "-a", "DisplayLink Manager"]:
            open_calls += 1
            return _proc(0)
        if cmd == ["tailscale", "status", "--peers=false"]:
            return _proc(0, stdout="100.64.0.1 mini-node macOS -\n")
        raise AssertionError(f"Unexpected command: {cmd}")

    fake_conn = MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.__exit__.return_value = False
    sock_factory = MagicMock(return_value=fake_conn)
    alert_mock = MagicMock()
    healer_mock = MagicMock()

    exit_code, receipt = run_post_boot_watchdog(
        repo_root=tmp_path,
        cmd_runner=fake_run,
        socket_factory=sock_factory,
        alert_sender=alert_mock,
        healer_runner=healer_mock,
        revive_wait_seconds=0.0,
    )

    assert exit_code == 0
    assert pgrep_calls == 2
    assert open_calls == 1
    dl_check = next(c for c in receipt.checks if c.name == "displaylink")
    assert dl_check.ok is True
    assert dl_check.revived is True
    assert alert_mock.call_count == 0
    assert healer_mock.call_count == 0


def test_tailscale_and_ssh_down_shouts_slack_and_triggers_healer_returns_one(
    tmp_path: Path,
) -> None:
    """When Tailscale or SSH fails, shouts to #meta-scuba-ui-watchdog, triggers isolated healer, exits 1."""

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if cmd == ["pgrep", "-x", "DisplayLinkUserAgent"]:
            return _proc(0, stdout="1234\n")
        if cmd == ["tailscale", "status", "--peers=false"]:
            return _proc(1, stderr="Tailscale is stopped.")
        if cmd in (["open", "-a", "Tailscale"], ["tailscale", "up"]):
            return _proc(0)
        raise AssertionError(f"Unexpected command: {cmd}")

    def failing_socket(*_args: object, **_kwargs: object) -> None:
        raise ConnectionRefusedError("Connection refused on 127.0.0.1:22")

    # Make tmp_path look like an isolated git worktree (.git file, non-master branch)
    (tmp_path / ".git").write_text("gitdir: /tmp/fake-worktree\n", encoding="utf-8")

    def combined_runner(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        if cmd[:2] == ["git", "rev-parse"]:
            return _proc(0, stdout="stream_cl_test\n")
        if "headless_healer" in " ".join(cmd):
            return _proc(0, stdout="healer_ok")
        return fake_run(cmd, **kwargs)

    with (
        patch("production.post_boot_watchdog.dispatch_metascuba_alert") as mock_alert,
        patch("production.post_boot_watchdog.subprocess.run", side_effect=combined_runner) as patched_run,
    ):
        mock_alert.return_value = (1, SimpleNamespace(status="SENT"))
        exit_code = main(
            ["--repo-root", str(tmp_path), "--revive-wait", "0"],
            socket_factory=failing_socket,
        )

        assert exit_code == 1
        assert mock_alert.call_count == 1
        alert_kwargs = mock_alert.call_args.kwargs
        assert alert_kwargs["channel"] == "#meta-scuba-ui-watchdog"
        assert "tailscale" in alert_kwargs["reason"].lower()
        assert "termius_ssh" in alert_kwargs["reason"].lower()

        healer_cmds = [
            call.args[0]
            for call in patched_run.call_args_list
            if any("headless_healer" in str(part) for part in call.args[0])
        ]
        assert len(healer_cmds) == 1
        assert "--repo-root" in healer_cmds[0]


def test_displaylink_still_down_after_revive_returns_one(tmp_path: Path) -> None:
    """When DisplayLink stays down after MAX_RETRIES revive attempts, alerts + triggers healer + exits 1."""

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if cmd == ["pgrep", "-x", "DisplayLinkUserAgent"]:
            return _proc(1)
        if cmd == ["open", "-a", "DisplayLink Manager"]:
            return _proc(0)
        if cmd == ["tailscale", "status", "--peers=false"]:
            return _proc(0)
        raise AssertionError(f"Unexpected command: {cmd}")

    fake_conn = MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.__exit__.return_value = False
    sock_factory = MagicMock(return_value=fake_conn)
    alert_mock = MagicMock(return_value=True)
    healer_mock = MagicMock(return_value=True)

    exit_code, receipt = run_post_boot_watchdog(
        repo_root=tmp_path,
        cmd_runner=fake_run,
        socket_factory=sock_factory,
        alert_sender=alert_mock,
        healer_runner=healer_mock,
        revive_wait_seconds=0.0,
    )

    assert exit_code == 1
    assert receipt.failures == ["displaylink: DisplayLinkUserAgent not running after revive attempt"]
    assert alert_mock.call_count == 1
    assert healer_mock.call_count == 1


def test_launch_agent_plist_is_valid() -> None:
    """Validates production/com.fde.post.boot.watchdog.plist XML and LaunchAgent keys."""
    plist_path = Path(__file__).resolve().parent / "com.fde.post.boot.watchdog.plist"
    assert plist_path.is_file()
    data = plistlib.loads(plist_path.read_bytes())
    assert data["Label"] == "com.fde.post.boot.watchdog"
    assert data["RunAtLoad"] is True
    prog_args = data["ProgramArguments"]
    assert len(prog_args) > 0
    assert "-m" in prog_args
    assert "production.post_boot_watchdog" in prog_args


def test_tailscale_down_auto_revived_passes_with_sleep_and_revived_true(tmp_path: Path) -> None:
    """When tailscale status fails initially, check_tailscale revives via open+up, sleeps, rechecks, returns revived=True."""
    commands: list[list[str]] = []
    status_calls = 0

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal status_calls
        commands.append(cmd)
        if cmd == ["pgrep", "-x", "DisplayLinkUserAgent"]:
            return _proc(0, stdout="1234\n")
        if cmd == ["tailscale", "status", "--peers=false"]:
            status_calls += 1
            return _proc(1, stderr="Tailscale is stopped.") if status_calls == 1 else _proc(0, stdout="100.64.0.1\n")
        if cmd in (["open", "-a", "Tailscale"], ["tailscale", "up"]):
            return _proc(0)
        raise AssertionError(f"Unexpected command: {cmd}")

    fake_conn = MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.__exit__.return_value = False
    sock_factory = MagicMock(return_value=fake_conn)
    alert_mock = MagicMock()
    healer_mock = MagicMock()

    with patch("production.post_boot_watchdog.time.sleep") as mock_sleep:
        exit_code, receipt = run_post_boot_watchdog(
            repo_root=tmp_path,
            cmd_runner=fake_run,
            socket_factory=sock_factory,
            alert_sender=alert_mock,
            healer_runner=healer_mock,
            revive_wait_seconds=1.5,
        )

    assert exit_code == 0
    assert status_calls == 2
    assert commands.count(["open", "-a", "Tailscale"]) == 1
    assert commands.count(["tailscale", "up"]) == 1
    mock_sleep.assert_called_once_with(1.5)
    ts_check = next(c for c in receipt.checks if c.name == "tailscale")
    assert ts_check.ok is True
    assert ts_check.revived is True
    assert alert_mock.call_count == 0
    assert healer_mock.call_count == 0


def test_tailscale_still_down_after_max_retries_returns_failed(tmp_path: Path) -> None:
    """When tailscale status stays failing after MAX_RETRIES=2 revive attempts, returns ok=False and exits 1."""
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        commands.append(cmd)
        if cmd == ["pgrep", "-x", "DisplayLinkUserAgent"]:
            return _proc(0, stdout="1234\n")
        if cmd == ["tailscale", "status", "--peers=false"]:
            return _proc(1, stderr="Tailscale is stopped.")
        if cmd in (["open", "-a", "Tailscale"], ["tailscale", "up"]):
            return _proc(0)
        raise AssertionError(f"Unexpected command: {cmd}")

    with patch("production.post_boot_watchdog.time.sleep") as mock_sleep:
        ts_result = check_tailscale(cmd_runner=fake_run, revive_wait_seconds=2.5)

    assert ts_result.name == "tailscale"
    assert ts_result.ok is False
    assert ts_result.revived is False
    assert commands.count(["tailscale", "status", "--peers=false"]) == 1 + MAX_RETRIES
    assert commands.count(["open", "-a", "Tailscale"]) == MAX_RETRIES
    assert commands.count(["tailscale", "up"]) == MAX_RETRIES
    assert mock_sleep.call_count == MAX_RETRIES
    mock_sleep.assert_called_with(2.5)

    commands.clear()
    fake_conn = MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.__exit__.return_value = False
    sock_factory = MagicMock(return_value=fake_conn)
    alert_mock = MagicMock(return_value=True)
    healer_mock = MagicMock(return_value=True)

    with patch("production.post_boot_watchdog.time.sleep"):
        exit_code, receipt = run_post_boot_watchdog(
            repo_root=tmp_path,
            cmd_runner=fake_run,
            socket_factory=sock_factory,
            alert_sender=alert_mock,
            healer_runner=healer_mock,
            revive_wait_seconds=1.0,
        )

    assert exit_code == 1
    ts_check = next(c for c in receipt.checks if c.name == "tailscale")
    assert ts_check.ok is False
    assert alert_mock.call_count == 1
    assert healer_mock.call_count == 1

