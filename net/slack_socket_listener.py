"""Inbound Slack Socket Mode listener for Piper Master."""

from __future__ import annotations

import hashlib
import subprocess
from typing import Callable, Optional

ALLOWED_USER_ID = "U0AE2LJRVME"
EXIT_1_SHOUT_CHANNEL = "C0AK4JKSM6K"


def compute_dedup_key(event_id: str, user_id: str, command: str) -> str:
    """Returns deterministic SHA-256 dedup key for an inbound Slack event."""
    payload = f"{event_id}:{user_id}:{command.strip()}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def is_authorized_user(user_id: str) -> bool:
    """Enforces single-operator Slack User ID allowlist."""
    return user_id == ALLOWED_USER_ID


def route_piper_command(
    command: str,
    user_id: str,
    runner: Optional[Callable[[list[str]], int]] = None,
) -> int:
    """Routes authorized Slack commands to bin/piper; rejects unauthorized callers."""
    if not is_authorized_user(user_id):
        return 1
    cmd = command.strip()
    if not cmd:
        return 1
    argv = ["bin/piper"] + cmd.split()
    if runner is not None:
        return runner(argv)
    proc = subprocess.run(argv, check=False)
    return proc.returncode
