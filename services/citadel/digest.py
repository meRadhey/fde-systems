"""services.citadel.digest: Deterministic Slack Pro Executive Digest."""

from __future__ import annotations

import argparse
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Dict, Optional, Sequence

from net.slack_master import _default_http_post, get_master_tokens
from services.citadel.aggregator import collect_iron_triangle
from services.citadel.slo_budget import CitadelSLOBudgetEnforcer

DEFAULT_DIGEST_CHANNEL = "#citadel-digest"


def resolve_citadel_digest_channel(repo_root: Optional[Path] = None) -> str:
    """Resolves Citadel digest Slack channel from env, repo slack_config.json, or fallback."""
    env_ch = (os.getenv("CITADEL_DIGEST_CHANNEL") or "").strip()
    if env_ch:
        return env_ch
    root = repo_root or Path(__file__).resolve().parents[2]
    for rel in (".agents/slack_config.json", ".citc/slack_config.json"):
        cfg_path = root / rel
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                ch = (data.get("channels", {}) or {}).get("citadel", "")
                if isinstance(ch, str) and ch.strip():
                    return ch.strip()
            except Exception:
                continue
    return DEFAULT_DIGEST_CHANNEL


def format_digest_text(snapshot: Dict[str, Any]) -> str:
    """Formats an Iron Triangle snapshot into a concise Slack Pro summary."""
    status = "GREEN (Exit 0)" if snapshot["exit_code"] == 0 else "RED (Exit 1)"
    failed = ", ".join(snapshot["failed_services"]) or "None"
    base_text = (
        f"*[CITADEL CoS DIGEST]* {snapshot['day']} | {snapshot['timestamp_utc']}\n"
        f"• *Status:* {status}\n"
        f"• *NO_DATA / Failed Services:* {failed}\n"
        f"• *Memory Bank Hits:* {snapshot['memory_hits']}\n"
        f"• *Unit Cost:* `${snapshot['cost_usd_str']}` USD"
    )
    slo_report = snapshot.get("slo_report")
    if isinstance(slo_report, dict):
        slo_state = "COMPLIANT (Exit 0)" if slo_report.get("compliant") else "BREACHED (Exit 1)"
        return f"{base_text}\n• *SLO Budget:* {slo_state}"
    return base_text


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
    payload: Dict[str, Any] = {
        "channel": channel,
        "text": format_digest_text(snapshot),
    }
    headers = {
        "Authorization": f"Bearer {bot_token}",
        "Content-Type": "application/json; charset=utf-8",
    }
    res = _default_http_post("https://slack.com/api/chat.postMessage", payload, headers)
    return bool(res.get("ok"))


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint that collects the Iron Triangle snapshot and sends the Slack digest."""
    parser = argparse.ArgumentParser(description="Send Citadel daily Slack executive digest.")
    parser.add_argument(
        "--channel",
        default=resolve_citadel_digest_channel(),
        help="Target Slack channel ID or name (default: CITADEL_DIGEST_CHANNEL, slack_config.json, or #citadel-digest)",
    )
    args = parser.parse_args(argv)
    t0 = time.monotonic()
    snapshot = collect_iron_triangle()
    slo_report_raw = snapshot.get("slo_report")
    if isinstance(slo_report_raw, dict) and not slo_report_raw.get("compliant", True):
        breached = ", ".join(slo_report_raw.get("breached_slos") or [])
        sys.stderr.write(f"[CITADEL-SLO] FAIL-CLOSED BREACH (Exit 1): {breached}\n")
        return 1

    enforcer = CitadelSLOBudgetEnforcer()
    elapsed_ms = Decimal(str(round((time.monotonic() - t0) * 1000.0, 3)))
    enforcer.record_digest_latency(elapsed_ms)
    slo_report = enforcer.evaluate()
    if not slo_report.compliant:
        breached = ", ".join(slo_report.breached_slos)
        sys.stderr.write(f"[CITADEL-SLO] FAIL-CLOSED LATENCY BREACH (Exit 1): {breached}\n")
        return 1

    ok = send_slack_digest(args.channel, snapshot)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
