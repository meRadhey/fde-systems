"""Hermetic unit tests for net.slack_socket_listener."""

from unittest.mock import MagicMock, patch

from net.slack_socket_listener import (
    ALLOWED_USER_ID,
    EXIT_1_SHOUT_CHANNEL,
    DedupCache,
    compute_dedup_key,
    handle_app_mention,
    handle_block_action,
    is_authorized_user,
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
    assert EXIT_1_SHOUT_CHANNEL == "C0AK4JKSM6K"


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


def test_run_socket_mode_prefers_master_tokens_ssot(monkeypatch) -> None:
    monkeypatch.setenv("SLACK_APP_TOKEN", "env-app")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "env-bot")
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
        rc = run_socket_mode()
    assert rc == 0
    fake_web_cls.assert_called_once_with(token="dummy-master-bot-token")
    fake_sm_cls.assert_called_once_with(app_token="dummy-lifeops-app-token", web_client="web-client")
    fake_sm_instance.connect.assert_called_once_with()
    fake_event_instance.wait.assert_called_once_with()


def test_run_socket_mode_falls_back_to_environ(monkeypatch) -> None:
    monkeypatch.delenv("LIFEOPS_SLACK_APP_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_MASTER_BOT_TOKEN", raising=False)
    monkeypatch.setenv("SLACK_APP_TOKEN", "env-app")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "env-bot")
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
        rc = run_socket_mode()
    assert rc == 0
    fake_web_cls.assert_called_once_with(token="env-bot")
    fake_sm_cls.assert_called_once_with(app_token="env-app", web_client="web-client")


def test_run_socket_mode_returns_1_when_tokens_missing(monkeypatch) -> None:
    monkeypatch.delenv("LIFEOPS_SLACK_APP_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_MASTER_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    with (
        patch("net.slack_socket_listener.get_master_tokens", return_value={"bot_token": "", "user_token": "", "app_token": ""}),
        patch("net.slack_socket_listener.get_secret", return_value=""),
    ):
        assert run_socket_mode() == 1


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
    mock_run.assert_called_once_with(["bin/piper", "doctor"], capture_output=True, text=True, check=False)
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


def test_run_socket_mode_retries_connect_on_oserror_and_replies_in_thread(monkeypatch) -> None:
    from urllib.error import URLError

    monkeypatch.setenv("SLACK_APP_TOKEN", "env-app")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "env-bot")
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
        rc = run_socket_mode()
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
