"""Hermetic unit tests for net.slack_socket_listener."""

from net.slack_socket_listener import (
    ALLOWED_USER_ID,
    EXIT_1_SHOUT_CHANNEL,
    DedupCache,
    compute_dedup_key,
    handle_app_mention,
    handle_block_action,
    is_authorized_user,
    route_piper_command,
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
