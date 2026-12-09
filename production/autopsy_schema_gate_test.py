"""Hermetic unit tests for production.autopsy_schema_gate."""

from production.autopsy_schema_gate import (
    CONTROL_PLANE_TELEMETRY_CHANNEL,
    EXIT_1_SHOUT_CHANNEL,
    is_telemetry_channel_allowed,
    validate_stop_receipt,
    verify_socket_mode_token,
)


def test_stop_receipt_pydantic_gate_0_1() -> None:
    valid = {
        "agent_name": "piper-master",
        "cl_id": "CL_20261209_c039d0bf",
        "gates": [{"gate": "PRESUBMIT", "exit_code": 0, "result": "PASSED"}],
    }
    assert validate_stop_receipt(valid) == 0
    assert validate_stop_receipt({"agent_name": "piper-master"}) == 1


def test_control_plane_telemetry_allowlist() -> None:
    assert is_telemetry_channel_allowed(CONTROL_PLANE_TELEMETRY_CHANNEL, "telemetry") is True
    assert is_telemetry_channel_allowed(CONTROL_PLANE_TELEMETRY_CHANNEL, "service_alert") is False
    assert is_telemetry_channel_allowed(EXIT_1_SHOUT_CHANNEL, "exit_1_shout") is True


def test_socket_mode_xapp_token_check() -> None:
    assert verify_socket_mode_token("xapp-" + "dummy-test-token") == 0
    assert verify_socket_mode_token("xoxb-" + "invalid") == 1
