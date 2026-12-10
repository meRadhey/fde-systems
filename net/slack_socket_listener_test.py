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
    monkeypatch.setenv("SLACK_APP_TOKEN", "env-app")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "env-bot")
    fake_sm_instance = MagicMock()
    fake_sm_instance.socket_mode_request_listeners = []
    fake_sm_cls = MagicMock(return_value=fake_sm_instance)
    fake_web_cls = MagicMock(return_value="web-client")
    fake_event_instance = MagicMock()
    with (
        patch("net.slack_socket_listener.get_master_tokens", return_value={"bot_token": "", "user_token": "", "app_token": ""}),
        patch("net.slack_socket_listener.get_secret", return_value=""),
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
