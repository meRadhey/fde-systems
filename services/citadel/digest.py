"""services.citadel.digest: Deterministic Slack Pro Executive Digest."""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from net.slack_master import _default_http_post, get_master_tokens


def format_digest_text(snapshot: Dict[str, Any]) -> str:
    """Formats an Iron Triangle snapshot into a concise Slack Pro summary."""
    status = "GREEN (Exit 0)" if snapshot["exit_code"] == 0 else "RED (Exit 1)"
    failed = ", ".join(snapshot["failed_services"]) or "None"
    return (
        f"*[CITADEL CoS DIGEST]* {snapshot['day']} | {snapshot['timestamp_utc']}\n"
        f"• *Status:* {status}\n"
        f"• *NO_DATA / Failed Services:* {failed}\n"
        f"• *Memory Bank Hits:* {snapshot['memory_hits']}\n"
        f"• *Unit Cost:* `${snapshot['cost_usd_str']}` USD"
    )


def send_slack_digest(
    channel: str,
    snapshot: Dict[str, Any],
    *,
    token: Optional[str] = None,
) -> bool:
    """Sends the executive digest via net.slack_master (Keychain SSOT)."""
    bot_token = token or get_master_tokens().get("bot_token", "")
    if not bot_token:
        return False
    payload = json.dumps(
        {
            "channel": channel,
            "text": format_digest_text(snapshot),
        }
    ).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {bot_token}",
        "Content-Type": "application/json; charset=utf-8",
    }
    res = _default_http_post("https://slack.com/api/chat.postMessage", headers, payload)
    return bool(res.get("ok"))
