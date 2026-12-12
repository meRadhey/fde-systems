"""Hermetic unit tests for net.slack_socket_listener."""

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from net.slack_socket_listener import (
    ALLOWED_USER_ID,
    DedupCache,
    SlackRoutingConfigError,
    compute_dedup_key,
    handle_app_mention,
    handle_block_action,
    is_authorized_user,
    resolve_allowed_user_id,
    resolve_exit_1_shout_channel,
    route_piper_command,
    run_socket_mode,
)


def test_auth_gate_allows_only_tuli() -> None:
    assert is_authorized_user(ALLOWED_USER_ID) is True
    assert is_authorized_user("U99999999") is False


def test_dedup_key_is_deterministic() -> None:
    k1 = compute_dedup_key("ev1", ALLOWED_USER_ID, "status")
    k2 = compute_dedup_key("ev1", ALLOWED_USER_ID, "status")
    assert k1 == k2
    assert len(k1) == 64


def test_route_piper_command_blocks_unauthorized() -> None:
    called = []
    rc = route_piper_command("status", "U00000000", runner=lambda argv: called.append(argv) or 0)
    assert rc == 1
    assert called == []


def test_route_piper_command_executes_authorized() -> None:
    called = []
    rc = route_piper_command("status", ALLOWED_USER_ID, runner=lambda argv: called.append(argv) or 0)
    assert rc == 0
    assert called == [["bin/piper", "status"]]


def test_resolve_exit_1_shout_channel_from_repo_config_and_keychain(tmp_path: Path, monkeypatch) -> None:
    for env_key in (
        "EXIT_1_SHOUT_CHANNEL",
        "PIPER_EXIT_1_SHOUT_CHANNEL",
        "SLACK_EXIT_1_SHOUT_CHANNEL",
        "SLACK_WATCHDOG_CHANNEL_ID",
    ):
        monkeypatch.delenv(env_key, raising=False)

    agents_dir = tmp_path / ".agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "slack_config.json").write_text(
        json.dumps({"exit_1_shout_channel_id": "C0DYNAMIC99"}),
        encoding="utf-8",
    )
    assert resolve_exit_1_shout_channel(repo_root=tmp_path) == "C0DYNAMIC99"

    # Falls back to .citc/slack_config.json channel_ids map when .agents config absent
    (agents_dir / "slack_config.json").unlink()
    citc_dir = tmp_path / ".citc"
    citc_dir.mkdir(parents=True)
    (citc_dir / "slack_config.json").write_text(
        json.dumps({"channel_ids": {"exit_1_shout": "C0CITC8888"}}),
        encoding="utf-8",
    )
    assert resolve_exit_1_shout_channel(repo_root=tmp_path) == "C0CITC8888"

    # Falls back to Keychain get_secret when no repo config or env var is present
    (citc_dir / "slack_config.json").unlink()
    with patch("net.slack_routing.get_secret", side_effect=lambda k: "C0KEYCHAIN7" if k == "EXIT_1_SHOUT_CHANNEL" else ""):
        assert resolve_exit_1_shout_channel(repo_root=tmp_path) == "C0KEYCHAIN7"


def test_resolve_exit_1_shout_channel_fails_closed_on_missing_or_invalid_config(
    tmp_path: Path, monkeypatch
) -> None:
    for env_key in (
        "EXIT_1_SHOUT_CHANNEL",
        "PIPER_EXIT_1_SHOUT_CHANNEL",
        "SLACK_EXIT_1_SHOUT_CHANNEL",
        "SLACK_WATCHDOG_CHANNEL_ID",
    ):
        monkeypatch.delenv(env_key, raising=False)

    # 1. Missing config + empty Keychain -> fail closed
    with patch("net.slack_routing.get_secret", return_value=""):
        with pytest.raises(SlackRoutingConfigError, match="Missing"):
            resolve_exit_1_shout_channel(repo_root=tmp_path, strict=True)

    # 2. Corrupt JSON config -> fail closed
    agents_dir = tmp_path / ".agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "slack_config.json").write_text("{corrupt_json", encoding="utf-8")
    with pytest.raises(SlackRoutingConfigError, match="Invalid Slack routing config"):
        resolve_exit_1_shout_channel(repo_root=tmp_path, strict=True)

    # 3. Invalid channel format -> fail closed
    (agents_dir / "slack_config.json").write_text(
        json.dumps({"exit_1_shout_channel_id": "invalid channel with spaces"}),
        encoding="utf-8",
    )
    with pytest.raises(SlackRoutingConfigError, match="Invalid Slack channel"):
        resolve_exit_1_shout_channel(repo_root=tmp_path, strict=True)


def test_resolve_allowed_user_id_from_repo_config(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("SLACK_ALLOWED_USER_ID", raising=False)
    monkeypatch.delenv("PIPER_ALLOWED_USER_ID", raising=False)
    monkeypatch.delenv("ALLOWED_USER_ID", raising=False)
    agents_dir = tmp_path / ".agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "slack_config.json").write_text(
        json.dumps({"allowed_user_id": "U0CUSTOMUSER"}),
        encoding="utf-8",
    )
    assert resolve_allowed_user_id(repo_root=tmp_path) == "U0CUSTOMUSER"


def test_handle_block_action_routes_and_dedups() -> None:
    called = []
    cache = DedupCache()
    payload = {
        "user": {"id": ALLOWED_USER_ID},
        "actions": [{"action_id": "verify_alert_ground_truth", "action_ts": "1796850000.1"}],
    }
    assert handle_block_action(payload, runner=lambda argv: called.append(argv) or 0, dedup=cache) == 0
    assert handle_block_action(payload, runner=lambda argv: called.append(argv) or 0, dedup=cache) == 0
    assert called == [["bin/piper", "doctor"]]


def test_handle_app_mention_strips_mention_and_blocks_stranger() -> None:
    called = []
    cache = DedupCache()
    assert handle_app_mention(
        {"user": "U99999999", "text": "<@U123> tap", "ts": "1.0"},
        runner=lambda argv: called.append(argv) or 0,
        dedup=cache,
    ) == 1
    assert handle_app_mention(
        {"user": ALLOWED_USER_ID, "text": "<@U123> tap", "ts": "2.0"},
        runner=lambda argv: called.append(argv) or 0,
        dedup=cache,
    ) == 0
    assert called == [["bin/piper", "tap"]]


def test_run_socket_mode_prefers_master_tokens_ssot(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SLACK_APP_TOKEN", "env-app")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "env-bot")
    monkeypatch.setenv("EXIT_1_SHOUT_CHANNEL", "C0TESTSHOUT")
    master_tokens = {
        "app_token": "dummy-lifeops-app-token",
        "bot_token": "dummy-master-bot-token",
        "user_token": "dummy-master-user-token",
    }
    fake_sm_instance = MagicMock()
    fake_sm_instance.socket_mode_request_listeners = []
    fake_sm_cls = MagicMock(return_value=fake_sm_instance)
    fake_web_cls = MagicMock(return_value="web-client")
    fake_event_instance = MagicMock()
    with (
        patch("net.slack_socket_listener.get_master_tokens", return_value=master_tokens),
        patch("net.slack_socket_listener.get_secret", return_value=""),
        patch("slack_sdk.socket_mode.SocketModeClient", fake_sm_cls),
        patch("slack_sdk.web.WebClient", fake_web_cls),
        patch("threading.Event", return_value=fake_event_instance),
    ):
        rc = run_socket_mode(repo_root=tmp_path)
    assert rc == 0
    fake_web_cls.assert_called_once_with(token="dummy-master-bot-token")
    fake_sm_cls.assert_called_once_with(app_token="dummy-lifeops-app-token", web_client="web-client")
    fake_sm_instance.connect.assert_called_once_with()
    fake_event_instance.wait.assert_called_once_with()


def test_run_socket_mode_falls_back_to_environ(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("LIFEOPS_SLACK_APP_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_MASTER_BOT_TOKEN", raising=False)
    monkeypatch.setenv("SLACK_APP_TOKEN", "env-app")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "env-bot")
    monkeypatch.setenv("EXIT_1_SHOUT_CHANNEL", "C0TESTSHOUT")
    fake_sm_instance = MagicMock()
    fake_sm_instance.socket_mode_request_listeners = []
    fake_sm_cls = MagicMock(return_value=fake_sm_instance)
    fake_web_cls = MagicMock(return_value="web-client")
    fake_event_instance = MagicMock()
    with (
        patch("base.keychain_vault.get_secret", return_value=None),
        patch("net.slack_master.get_secret", return_value=None),
        patch("net.slack_socket_listener.get_secret", return_value=None),
        patch("slack_sdk.socket_mode.SocketModeClient", fake_sm_cls),
        patch("slack_sdk.web.WebClient", fake_web_cls),
        patch("threading.Event", return_value=fake_event_instance),
    ):
        rc = run_socket_mode(repo_root=tmp_path)
    assert rc == 0
    fake_web_cls.assert_called_once_with(token="env-bot")
    fake_sm_cls.assert_called_once_with(app_token="env-app", web_client="web-client")


def test_run_socket_mode_returns_2_when_routing_or_tokens_missing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("LIFEOPS_SLACK_APP_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_MASTER_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    for env_key in (
        "EXIT_1_SHOUT_CHANNEL",
        "PIPER_EXIT_1_SHOUT_CHANNEL",
        "SLACK_EXIT_1_SHOUT_CHANNEL",
        "SLACK_WATCHDOG_CHANNEL_ID",
    ):
        monkeypatch.delenv(env_key, raising=False)

    with patch("net.slack_routing.get_secret", return_value=""):
        assert run_socket_mode(repo_root=tmp_path) == 2

    monkeypatch.setenv("EXIT_1_SHOUT_CHANNEL", "C0TESTSHOUT")
    with (
        patch("net.slack_socket_listener.get_master_tokens", return_value={"bot_token": "", "user_token": "", "app_token": ""}),
        patch("net.slack_socket_listener.get_secret", return_value=""),
    ):
        assert run_socket_mode(repo_root=tmp_path) == 2


def test_route_piper_command_returns_2_on_subprocess_timeout() -> None:
    replies: list[str] = []
    with patch(
        "net.slack_socket_listener.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["bin/piper", "doctor"], timeout=30),
    ):
        rc = route_piper_command("doctor", ALLOWED_USER_ID, reply_fn=replies.append)
    assert rc == 2
    assert len(replies) == 1
    assert "Exit 2" in replies[0]


def test_handle_app_mention_calls_reply_fn_with_subprocess_output() -> None:
    replies: list[str] = []
    cache = DedupCache()
    fake_proc = MagicMock(returncode=0, stdout="  doctor green\n", stderr="")
    with patch("net.slack_socket_listener.subprocess.run", return_value=fake_proc) as mock_run:
        rc = handle_app_mention(
            {"user": ALLOWED_USER_ID, "text": "<@U123> doctor", "ts": "10.0"},
            dedup=cache,
            reply_fn=replies.append,
        )
    assert rc == 0
    mock_run.assert_called_once_with(["bin/piper", "doctor"], capture_output=True, text=True, check=False, timeout=30)
    assert replies == ["Exit 0:\n```doctor green```"]


def test_handle_block_action_calls_reply_fn_with_stderr_fallback() -> None:
    replies: list[str] = []
    cache = DedupCache()
    fake_proc = MagicMock(returncode=1, stdout="", stderr="boom error")
    payload = {
        "user": {"id": ALLOWED_USER_ID},
        "actions": [{"action_id": "verify_alert_ground_truth", "action_ts": "1796850001.1"}],
    }
    with patch("net.slack_socket_listener.subprocess.run", return_value=fake_proc):
        rc = handle_block_action(payload, dedup=cache, reply_fn=replies.append)
    assert rc == 1
    assert replies == ["Exit 1:\n```boom error```"]


def test_run_socket_mode_retries_connect_on_oserror_and_replies_in_thread(tmp_path: Path, monkeypatch) -> None:
    from urllib.error import URLError

    monkeypatch.setenv("SLACK_APP_TOKEN", "env-app")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "env-bot")
    monkeypatch.setenv("EXIT_1_SHOUT_CHANNEL", "C0TESTSHOUT")
    fake_sm_instance = MagicMock()
    fake_sm_instance.socket_mode_request_listeners = []
    fake_sm_instance.connect.side_effect = [OSError("dns failure"), URLError("wake error"), None]
    fake_web_instance = MagicMock()
    fake_event_instance = MagicMock()
    fake_proc = MagicMock(returncode=0, stdout="ok", stderr="")

    with (
        patch("net.slack_socket_listener.get_master_tokens", return_value={"bot_token": "", "user_token": "", "app_token": ""}),
        patch("net.slack_socket_listener.get_secret", return_value=""),
        patch("slack_sdk.socket_mode.SocketModeClient", return_value=fake_sm_instance),
        patch("slack_sdk.web.WebClient", return_value=fake_web_instance),
        patch("threading.Event", return_value=fake_event_instance),
        patch("net.slack_socket_listener.time.sleep") as mock_sleep,
        patch("net.slack_socket_listener.subprocess.run", return_value=fake_proc),
    ):
        rc = run_socket_mode(repo_root=tmp_path)
        assert rc == 0
        assert fake_sm_instance.connect.call_count == 3
        assert mock_sleep.call_count == 2
        mock_sleep.assert_called_with(5)

        listener = fake_sm_instance.socket_mode_request_listeners[0]
        mention_req = MagicMock(
            envelope_id="env-1",
            type="events_api",
            payload={
                "event": {
                    "type": "app_mention",
                    "user": ALLOWED_USER_ID,
                    "text": "<@U123> doctor",
                    "channel": "C123",
                    "ts": "111.222",
                }
            },
        )
        listener(fake_sm_instance, mention_req)
        fake_web_instance.chat_postMessage.assert_called_with(
            channel="C123",
            thread_ts="111.222",
            text="Exit 0:\n```ok```",
        )

        action_req = MagicMock(
            envelope_id="env-2",
            type="interactive",
            payload={
                "user": {"id": ALLOWED_USER_ID},
                "channel": {"id": "C999"},
                "message": {"ts": "333.444", "thread_ts": "333.000"},
                "actions": [{"action_id": "verify_alert_ground_truth", "action_ts": "1796850002.1"}],
            },
        )
        listener(fake_sm_instance, action_req)
        fake_web_instance.chat_postMessage.assert_called_with(
            channel="C999",
            thread_ts="333.000",
            text="Exit 0:\n```ok```",
        )
