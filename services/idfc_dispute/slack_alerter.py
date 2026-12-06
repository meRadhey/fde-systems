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
from typing import Any, Dict, List, Optional

try:
    from base.trace import traced
except ImportError:
    def traced(span_name: Optional[str] = None):
        def decorator(fn):
            return fn
        return decorator


DEFAULT_OUTBOX_PATH = Path(".citc/slack_outbox.jsonl")


def _find_repo_root(start_path: Optional[Path] = None) -> Path:
    curr = (start_path or Path(__file__)).resolve()
    for parent in [curr] + list(curr.parents):
        if (parent / ".citc").is_dir() or (parent / "WORKSPACE").is_file() or (parent / ".git").is_dir():
            return parent
    return curr


@traced("idfc_dispute.slack_alerter.dispatch")
def dispatch_slack_alert(
    title: str,
    blocks: List[Dict[str, Any]],
    severity: str = "WARNING",
    now_utc: Optional[datetime] = None,
    mode: str = "dry_run",
    cl_id: Optional[str] = None,
    repo_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Proactively pushes Slack Block-Kit alerts.
    - Hermetic mode: records alert payload into .citc/slack_outbox.jsonl
    - Live mode: posts to SLACK_WEBHOOK_URL if available
    - External submit mode (--mode submit): hard-locked behind human Maker-Checker HMAC sign-off.
    """
    effective_now = now_utc or datetime.now(timezone.utc)
    root = repo_root or _find_repo_root()
    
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

    # 2. Live webhook dispatch if available and not purely offline
    webhook_url = os.environ.get("SLACK_WEBHOOK_URL")
    webhook_delivered = False
    if webhook_url and mode != "dry_run":
        try:
            req = urllib.request.Request(
                webhook_url,
                data=json.dumps({"text": title, "blocks": blocks}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                webhook_delivered = (resp.status == 200)
        except Exception:
            webhook_delivered = False

    return {
        "status": "DISPATCHED" if webhook_delivered else "QUEUED_HERMETIC",
        "severity": severity,
        "blocks_count": len(blocks),
        "outbox_path": str(outbox_file),
        "timestamp_iso": effective_now.isoformat(),
    }
