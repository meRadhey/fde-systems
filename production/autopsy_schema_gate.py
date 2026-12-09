"""Deterministic Stop-hook Pydantic V2 Autopsy Gate & Control-Plane Allowlist."""

from __future__ import annotations

from typing import List, Literal

from pydantic import BaseModel, Field

CONTROL_PLANE_TELEMETRY_CHANNEL = "C0CBC1TMQM7"  # #fde-control-plane
EXIT_1_SHOUT_CHANNEL = "C0AK4JKSM6K"  # #fde-piper-exit-1-shout


class GateCheck(BaseModel):
    """Single deterministic 0/1 gate check."""

    gate: str = Field(..., min_length=1)
    exit_code: Literal[0, 1]
    result: Literal["PASSED", "FAILED"]


class TaskAutopsyReceipt(BaseModel):
    """Canonical Pydantic V2 Stop-hook receipt."""

    agent_name: str = Field(..., min_length=1)
    cl_id: str = Field(..., min_length=1)
    gates: List[GateCheck] = Field(..., min_length=1)


def is_telemetry_channel_allowed(channel_id: str, event_type: str) -> bool:
    """Allows C0CBC1TMQM7 strictly for control-plane telemetry, never service alerts."""
    if channel_id == CONTROL_PLANE_TELEMETRY_CHANNEL:
        return event_type == "telemetry"
    return channel_id == EXIT_1_SHOUT_CHANNEL and event_type == "exit_1_shout"


def verify_socket_mode_token(app_token: str) -> int:
    """Returns 0 if xapp- app-level token is valid, else 1."""
    return 0 if app_token.startswith("xapp-") and len(app_token) > 10 else 1


def validate_stop_receipt(payload: dict) -> int:
    """Validates Stop-hook payload against TaskAutopsyReceipt; returns 0 or 1."""
    try:
        TaskAutopsyReceipt.model_validate(payload)
        return 0
    except Exception:
        return 1
