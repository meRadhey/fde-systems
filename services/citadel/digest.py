"""services.citadel.digest: Deterministic Slack Pro Executive Digest."""

from __future__ import annotations

import argparse
import json
import os
from typing import Any, Dict, Optional, Sequence

from net.slack_master import _default_http_post, get_master_tokens
from services.citadel.aggregator import collect_iron_triangle

DEFAULT_DIGEST_CHANNEL = "#citadel-digest"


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


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint that collects the Iron Triangle snapshot and sends the Slack digest."""
    parser = argparse.ArgumentParser(description="Send Citadel daily Slack executive digest.")
    parser.add_argument(
        "--channel",
        default=os.getenv("CITADEL_DIGEST_CHANNEL") or DEFAULT_DIGEST_CHANNEL,
        help="Target Slack channel ID or name (default: CITADEL_DIGEST_CHANNEL or #citadel-digest)",
    )
    args = parser.parse_args(argv)
    snapshot = collect_iron_triangle()
    ok = send_slack_digest(args.channel, snapshot)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
