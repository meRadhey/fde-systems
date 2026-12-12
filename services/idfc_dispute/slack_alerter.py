"""
Slack Block-Kit Alerter and Proactive Push Dispatcher for IDFC Dispute Engine.
Supports hermetic mode (.citc/slack_outbox.jsonl), live webhook dispatch,
and human Maker-Checker HMAC sign-off gate (production/tool_proxy.py) for external submission.
"""

from __future__ import annotations
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import urllib.request
from typing import Any, Callable, Dict, List, Optional

try:
    from base.trace import traced
except ImportError:
    def traced(span_name: Optional[str] = None):
        def decorator(fn):
            return fn
        return decorator

from net import slack_master
from production.slack_notifier import (
    _read_repo_slack_config,
    resolve_watchdog_channel_id,
)


DEFAULT_OUTBOX_PATH = Path(".citc/slack_outbox.jsonl")


def _find_repo_root(start_path: Optional[Path] = None) -> Path:
    curr = (start_path or Path(__file__)).resolve()
    for parent in [curr] + list(curr.parents):
        if (parent / ".citc").is_dir() or (parent / "WORKSPACE").is_file() or (parent / ".git").is_dir():
            return parent
    return curr


def resolve_idfc_slack_channel(
    repo_root: Optional[Path] = None,
    channel: Optional[str] = None,
) -> str:
    """Resolves IDFC dispute Slack channel dynamically from repo config, env, or watchdog default."""
    if channel and str(channel).strip():
        return str(channel).strip()
    root = repo_root or _find_repo_root()
    cfg = _read_repo_slack_config(root)
    channel_ids = cfg.get("channel_ids") if isinstance(cfg.get("channel_ids"), dict) else {}
    if isinstance(channel_ids.get("idfc_dispute"), str) and channel_ids["idfc_dispute"].strip():
        return channel_ids["idfc_dispute"].strip()
    return resolve_watchdog_channel_id(repo_root=root, preferred_channel="idfc_dispute")


def _format_blocks_summary(title: str, blocks: List[Dict[str, Any]]) -> str:
    lines = [f"*{title}*"]
    for block in blocks:
        text_obj = block.get("text")
        if isinstance(text_obj, dict) and text_obj.get("text"):
            lines.append(str(text_obj["text"]))
        for field in block.get("fields", []) or []:
            if isinstance(field, dict) and field.get("text"):
                lines.append(str(field["text"]))
    return "\n".join(lines)


@traced("idfc_dispute.slack_alerter.dispatch")
def dispatch_slack_alert(
    title: str,
    blocks: List[Dict[str, Any]],
    severity: str = "WARNING",
    now_utc: Optional[datetime] = None,
    mode: str = "dry_run",
    cl_id: Optional[str] = None,
    repo_root: Optional[Path] = None,
    channel: Optional[str] = None,
    slack_client: Optional[Any] = None,
    http_post: Optional[Callable[[str, Dict[str, Any], Dict[str, str]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Proactively pushes Slack Block-Kit alerts.
    - Hermetic mode: records alert payload into .citc/slack_outbox.jsonl
    - Live mode: dispatches via net.slack_master + dynamic repo config (or SLACK_WEBHOOK_URL fallback)
    - External submit mode (--mode submit): hard-locked behind human Maker-Checker HMAC sign-off.
    """
    effective_now = now_utc or datetime.now(timezone.utc)
    root = repo_root or _find_repo_root()
    target_channel = resolve_idfc_slack_channel(repo_root=root, channel=channel)
    
    # Gate: External dispatch requires Maker-Checker authorization
    if mode == "submit":
        try:
            from production.tool_proxy import intercept_privileged_action
            authorized, reason = intercept_privileged_action(
                action="submit",
                actor="idfc-litigation-agent",
                cl_id=cl_id or "CL_20261128_00000004",
                justification=f"Dispute escalation alert: {title}",
                repo_root=root,
            )
            if not authorized:
                raise PermissionError(
                    f"Maker-Checker HMAC authorization failed for external submit: {reason}"
                )
        except ImportError:
            # Fallback if tool_proxy not on path
            if os.environ.get("PIPER_HUMAN_APPROVED") != "1" and os.environ.get("PIPER_MPA_APPROVED") != "1":
                raise PermissionError(
                    "Maker-Checker HMAC sign-off required for external submit mode"
                )

    payload = {
        "timestamp_iso": effective_now.isoformat(),
        "severity": severity,
        "title": title,
        "channel": target_channel,
        "cl_id": cl_id or "CL_20261128_00000004",
        "mode": mode,
        "blocks": blocks,
    }

    # 1. Hermetic outbox record
    outbox_dir = root / ".citc"
    outbox_dir.mkdir(parents=True, exist_ok=True)
    outbox_file = outbox_dir / "slack_outbox.jsonl"
    with open(outbox_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(payload, sort_keys=True) + "\n")

    # 2. Live dispatch via net.slack_master (Keychain/env SSOT) or webhook fallback
    slack_master_delivered = False
    webhook_delivered = False
    delivery_error: Optional[str] = None
    if mode != "dry_run":
        alert_text = _format_blocks_summary(title, blocks)
        try:
            if slack_client is not None:
                res = slack_client.post_message(target_channel, alert_text)
                slack_master_delivered = bool(res.get("ok"))
            else:
                bot_token = slack_master.get_master_tokens().get("bot_token", "")
                if bot_token:
                    client = slack_master.SlackMasterClient(
                        bot_token=bot_token,
                        http_post=http_post,
                    )
                    res = client.post_message(target_channel, alert_text)
                    slack_master_delivered = bool(res.get("ok"))
        except Exception as exc:
            delivery_error = str(exc)

        webhook_url = os.environ.get("SLACK_WEBHOOK_URL")
        if not slack_master_delivered and webhook_url:
            try:
                req = urllib.request.Request(
                    webhook_url,
                    data=json.dumps({"text": title, "blocks": blocks}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    webhook_delivered = (resp.status == 200)
            except Exception as exc:
                webhook_delivered = False
                if delivery_error is None:
                    delivery_error = str(exc)

    receipt: Dict[str, Any] = {
        "status": "DISPATCHED" if (slack_master_delivered or webhook_delivered) else "QUEUED_HERMETIC",
        "severity": severity,
        "channel": target_channel,
        "slack_master_dispatched": slack_master_delivered,
        "blocks_count": len(blocks),
        "outbox_path": str(outbox_file),
        "timestamp_iso": effective_now.isoformat(),
    }
    if delivery_error:
        receipt["delivery_error"] = delivery_error
    return receipt
