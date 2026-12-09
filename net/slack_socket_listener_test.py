"""Hermetic unit tests for net.slack_socket_listener."""

from net.slack_socket_listener import (
    ALLOWED_USER_ID,
    EXIT_1_SHOUT_CHANNEL,
    compute_dedup_key,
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
