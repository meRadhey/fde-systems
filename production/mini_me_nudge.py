# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Mini-Me 24h proactive idle pending-task nudge via LifeOps self-DM failover."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Callable, Optional


def _parse_utc_timestamp(raw_ts: Any) -> datetime:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise ValueError("Missing or invalid timestamp")
    normalized = raw_ts.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_nudge_message(top_steps: list[str], age_hours: float) -> str:
    """Format a concise single-line nudge containing up to 3 pending steps."""
    cleaned = [" ".join(step.split()) for step in top_steps[:3]]
    joined = " | ".join(cleaned)
    return f"Mini-Me {int(age_hours)}h Idle Nudge: {joined}"


def _default_sender(message: str) -> bool:
    """Dispatch nudge via services.life_ops.life_ops_notifier.send_tuli_self_dm_failover."""
    from services.life_ops import life_ops_notifier

    module_fn = getattr(life_ops_notifier, "send_tuli_self_dm_failover", None)
    if callable(module_fn):
        return bool(module_fn(message))

    bot_token, channel_id, dm_user_id = life_ops_notifier.get_lifeops_credentials()
    notifier = life_ops_notifier.LifeOpsNotifier(
        bot_token=bot_token,
        channel_id=channel_id,
        dm_user_id=dm_user_id,
    )
    incident_key = f"mini_me_nudge_{hashlib.sha256(message.encode('utf-8')).hexdigest()[:12]}"
    return bool(notifier.send_tuli_self_dm_failover(incident_key=incident_key, message=message))


def check_and_nudge_pending(
    handoff_path: str | Path,
    now_utc: Optional[datetime] = None,
    stale_hours: float = 24,
    sender: Optional[Callable[[str], Any]] = None,
) -> int:
    """Check handoff JSON for stale pending_next_steps and dispatch a 1-line nudge.

    Returns 0 on success or no-op (missing file, empty steps, not stale), 1 on error.
    """
    path = Path(handoff_path)
    if not path.is_file():
        return 0

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"[MINI_ME_NUDGE_ERROR] Failed reading {path}: {exc}\n")
        return 1

    if not isinstance(payload, dict):
        sys.stderr.write(f"[MINI_ME_NUDGE_ERROR] Expected JSON object in {path}\n")
        return 1

    raw_steps = payload.get("pending_next_steps")
    if not raw_steps:
        return 0
    if not isinstance(raw_steps, list):
        sys.stderr.write(f"[MINI_ME_NUDGE_ERROR] pending_next_steps must be a list in {path}\n")
        return 1

    steps = [str(step).strip() for step in raw_steps if str(step).strip()]
    if not steps:
        return 0

    try:
        raw_ts = payload.get("timestamp_iso") or payload.get("updated_at_utc")
        handoff_dt = _parse_utc_timestamp(raw_ts)
    except ValueError as exc:
        sys.stderr.write(f"[MINI_ME_NUDGE_ERROR] Invalid handoff timestamp in {path}: {exc}\n")
        return 1

    current_utc = now_utc or datetime.now(timezone.utc)
    if current_utc.tzinfo is None:
        current_utc = current_utc.replace(tzinfo=timezone.utc)
    else:
        current_utc = current_utc.astimezone(timezone.utc)

    age_hours = (current_utc - handoff_dt).total_seconds() / 3600.0
    if age_hours < stale_hours:
        return 0

    message = _format_nudge_message(steps[:3], age_hours=age_hours)
    dispatch = sender or _default_sender
    try:
        result = dispatch(message)
    except Exception as exc:
        sys.stderr.write(f"[MINI_ME_NUDGE_ERROR] Nudge dispatch failed: {exc}\n")
        return 1

    return 1 if result is False else 0
