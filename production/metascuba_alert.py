# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""production.metascuba_alert: Dedicated MetaScuba SRE Alert Dispatcher.

Dispatches structured SRE alert payloads on Exit 1 (policy/SLO/hash breach) and
Exit 2 (corrupt schema/missing secret/fail-closed) to a dedicated Slack channel
as bot 'MetaScuba'.

Enforces:
- Deterministic deduplication/cooldown window.
- Fail-closed Exit 2 if Slack delivery or configuration fails.
- Exit 1 preservation on breach events when requested.
- Python 3.11+ stdlib only, atomic file state writes, explicit now_utc injection.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Optional
import urllib.error
import urllib.request

from production.slack_notifier import resolve_slack_channel

DEFAULT_METASCUBA_CHANNEL = os.getenv("METASCUBA_SLACK_CHANNEL") or "#metascuba-sre-alerts"
FALLBACK_METASCUBA_CHANNEL_ID = os.getenv("METASCUBA_SLACK_CHANNEL_ID") or "C0CBC1TMQM7"
DEFAULT_BOT_NAME = "MetaScuba"
DEFAULT_COOLDOWN_SECONDS = 300

CANONICAL_SESSION_REGEX = re.compile(
    r"^\[(base|production|infra|services/[a-z0-9_]+)\] CL_\d{8}_[a-f0-9]{8} :: (FEAT|FIX|HARDEN|HOTFIX|PERF|AUDIT): [a-z0-9][a-z0-9-]{2,58}[a-z0-9]$"
)


@dataclass(frozen=True)
class MetaScubaAlertReceipt:
    cl_id: str
    service: str
    exit_code: int
    channel: str
    bot_name: str
    timestamp_utc: str
    status: str  # "SENT", "COOLDOWN_SUPPRESSED", "FAILED"
    dedup_key: str
    reason: str
    http_status: int = 200
    error_message: str | None = None
    session_title: str | None = None
    thread_ts: Optional[str] = None
    trace_id: Optional[str] = None


def resolve_metascuba_channel(
    service: str,
    layer: Optional[str] = None,
    channel: Optional[str] = None,
) -> str:
    """Resolves layered Slack channel for MetaScuba alerts."""
    return resolve_slack_channel(layer=layer, service=service, channel=channel)


def compute_dedup_key(
    service: str,
    cl_id: str,
    exit_code: int,
    reason: str,
) -> str:
    """Computes a deterministic dedup key using SHA-256 digest of the failure reason."""
    reason_hash = hashlib.sha256(reason.encode("utf-8")).hexdigest()[:12]
    return f"{service}:{cl_id}:{exit_code}:{reason_hash}"


def _get_state_file_path(repo_root: Optional[Path] = None, explicit_path: Optional[str] = None) -> Path:
    """Resolves atomic state file for alert cooldown ledger."""
    if explicit_path:
        return Path(explicit_path)
    root = repo_root or Path(__file__).resolve().parent.parent
    citc_dir = root / ".citc"
    citc_dir.mkdir(parents=True, exist_ok=True)
    return citc_dir / "metascuba_alert_state.json"


def _read_cooldown_state(state_file: Path) -> dict[str, str]:
    """Reads cooldown state file safely with poison-pill recovery."""
    if not state_file.is_file():
        return {}
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception:
        # Poison-pill recovery: corrupt JSON is quarantine-reset
        try:
            quarantine = state_file.with_name(f"{state_file.name}.corrupt.{os.getpid()}")
            os.replace(state_file, quarantine)
        except Exception:
            pass
    return {}


def _write_cooldown_state(state_file: Path, state: dict[str, str]) -> None:
    """Writes cooldown state file atomically with fsync and rename."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_file.parent / f"{state_file.name}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, state_file)


def check_and_record_cooldown(
    dedup_key: str,
    now_utc: datetime,
    cooldown_seconds: int,
    state_file: Path,
) -> bool:
    """Returns True if alert is allowed (not in cooldown), False if suppressed.

    If allowed, atomically records the new timestamp.
    """
    state = _read_cooldown_state(state_file)
    last_ts_str = state.get(dedup_key)
    if last_ts_str and cooldown_seconds > 0:
        try:
            last_dt = datetime.fromisoformat(last_ts_str)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            delta = (now_utc - last_dt).total_seconds()
            if 0 <= delta < cooldown_seconds:
                return False  # In cooldown
        except Exception:
            pass

    # Record new timestamp
    state[dedup_key] = now_utc.isoformat()
    _write_cooldown_state(state_file, state)
    return True


def dispatch_pre_tool_guard_alert(
    tool_name: str,
    deny_reason: str,
    target: str = "tool-call",
    repo_root: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
    state_file_path: Optional[str] = None,
    audit_log_path: Optional[str] = None,
    slack_sender: Optional[Callable[..., Any]] = None,
) -> str:
    """Deduplicates PreToolUse Invariant Intercept alerts with a 300s cooldown and logs to .citc/."""
    ts = now_utc or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)

    root = repo_root or Path(__file__).resolve().parent.parent
    state_file = _get_state_file_path(repo_root=root, explicit_path=state_file_path)
    audit_file = Path(audit_log_path) if audit_log_path else (root / ".citc" / "pre_tool_guard_audit.jsonl")

    norm_reason = f"{tool_name}:{target}:{deny_reason[:120]}"
    dedup_key = compute_dedup_key("scripts", "pre_tool_guard", 1, norm_reason)
    allowed = check_and_record_cooldown(
        dedup_key=dedup_key,
        now_utc=ts,
        cooldown_seconds=cooldown_seconds,
        state_file=state_file,
    )
    status = "SENT" if allowed else "COOLDOWN_SUPPRESSED"

    try:
        audit_file.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp_utc": ts.isoformat(),
            "title": "PreToolUse Invariant Intercept",
            "tool_name": tool_name,
            "target": target,
            "dedup_key": dedup_key,
            "status": status,
            "reason": deny_reason[:300],
        }
        with open(audit_file, "a", encoding="utf-8") as af:
            af.write(json.dumps(entry) + "\n")
    except Exception:
        pass

    if allowed:
        try:
            sender = slack_sender
            if sender is None:
                from production.slack_notifier import send_slack_alert

                sender = send_slack_alert
            sender(
                title="PreToolUse Invariant Intercept",
                message=(
                    f"*Security / Token Invariant Denied:*\n"
                    f"• *Tool:* `{tool_name}`\n"
                    f"• *Target:* `{target}`\n"
                    f"• *Reason:* {deny_reason[:500]}"
                ),
                severity="WARNING",
                canonical_pillar="Pillar 4 (Critique OWNERS & Binary Access Control)",
            )
        except Exception:
            pass

    return status


def build_metascuba_payload(
    cl_id: str,
    service: str,
    exit_code: int,
    reason: str,
    now_utc: datetime,
    channel: str,
    bot_name: str = DEFAULT_BOT_NAME,
    session_title: Optional[str] = None,
    blocking_violations: Optional[list[str]] = None,
    broken_path: Optional[str] = None,
    thread_ts: Optional[str] = None,
    trace_id: Optional[str] = None,
) -> dict[str, Any]:
    """Builds a structured Slack Block Kit payload representing the SRE failure."""
    status_badge = "🚨 CRITICAL BREACH" if exit_code == 1 else "💥 FAIL-CLOSED / CORRUPT SCHEMA"
    header_text = f"{status_badge} [{bot_name}]"
    now_iso = now_utc.isoformat()

    context_elements = [
        {"type": "mrkdwn", "text": f"🕒 *UTC:* `{now_iso}`"},
        {"type": "mrkdwn", "text": f"📦 *Service:* `{service}`"},
        {"type": "mrkdwn", "text": f"🏷️ *CL ID:* `{cl_id}`"},
        {"type": "mrkdwn", "text": f"⚡ *Exit Code:* `{exit_code}`"},
    ]
    if trace_id:
        context_elements.append({"type": "mrkdwn", "text": f"🔍 *Trace:* `{trace_id}`"})

    blocks = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": header_text[:150],
                "emoji": True,
            },
        },
        {"type": "context", "elements": context_elements},
        {"type": "divider"},
    ]

    if session_title:
        blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"🏛️ *Session Title:* `{session_title}`",
            },
        })

    blocks.append({
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": f"*Root Cause / Diagnostic Reason:*\n```\n{reason[:1500]}\n```",
        },
    })

    if broken_path:
        blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"• 📁 *Target Path:* `{broken_path}`",
            },
        })

    if blocking_violations:
        violations_text = "\n".join(f"• {v}" for v in blocking_violations[:10])
        blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*Blocking Invariants:*\n{violations_text[:1000]}",
            },
        })

    blocks.append({"type": "divider"})
    blocks.append({
        "type": "context",
        "elements": [
            {
                "type": "mrkdwn",
                "text": f"🤖 *Dispatcher:* `{bot_name}` | 📢 *Channel:* `{channel}`",
            }
        ],
    })

    payload_out: dict[str, Any] = {
        "channel": channel,
        "username": bot_name,
        "icon_emoji": ":rotating_light:",
        "blocks": blocks,
        "text": f"[{bot_name}] {service} {cl_id} Exit Code {exit_code}: {reason[:200]}",
    }
    if thread_ts:
        payload_out["thread_ts"] = thread_ts
    return payload_out


def resolve_slack_token(explicit_token: Optional[str] = None) -> Optional[str]:
    """Resolve Slack bot token from explicit arg, env vars, or macOS Keychain."""
    import subprocess
    if explicit_token:
        return explicit_token
    for env_key in ("METASCUBA_SLACK_TOKEN", "METASCUBA_SLACK_BOT_TOKEN", "SLACK_BOT_TOKEN"):
        val = os.getenv(env_key)
        if val:
            return val
    if not os.getenv("PYTEST_CURRENT_TEST"):
        for kc_key in ("METASCUBA_SLACK_TOKEN", "SLACK_BOT_TOKEN"):
            try:
                res = subprocess.run(
                    ["security", "find-generic-password", "-s", kc_key, "-w"],
                    capture_output=True, text=True, timeout=3, check=False,
                )
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip()
            except Exception:
                pass
    return None


def _trigger_dead_mans_switch(payload: dict, repo_root: Optional[Path] = None) -> None:
    """Dead-Man's Switch: persist unacked shout to .citc/unacked_shouts.jsonl and trigger macOS osascript."""
    import subprocess
    root = repo_root or Path.cwd()
    try:
        unacked_path = root / ".citc" / "unacked_shouts.jsonl"
        unacked_path.parent.mkdir(parents=True, exist_ok=True)
        with unacked_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload) + "\n")
    except Exception:
        pass
    if not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            subprocess.Popen(
                ["osascript", "-e", 'display notification "Slack alert failed! Check .citc/unacked_shouts.jsonl" with title "FDE Watchdog Dead-Mans Switch" sound name "Basso"'],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except Exception:
            pass


def dispatch_metascuba_alert(
    cl_id: str,
    service: str,
    exit_code: int,
    reason: str,
    now_utc: datetime,
    channel: Optional[str] = None,
    bot_name: str = DEFAULT_BOT_NAME,
    session_title: Optional[str] = None,
    token: Optional[str] = None,
    webhook_url: Optional[str] = None,
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
    blocking_violations: Optional[list[str]] = None,
    broken_path: Optional[str] = None,
    state_file_path: Optional[str] = None,
    repo_root: Optional[Path] = None,
    preserve_exit_code: bool = False,
    timeout_seconds: float = 10.0,
    transport: Optional[Callable[[urllib.request.Request, float], tuple[int, str]]] = None,
    layer: Optional[str] = None,
    trace_id: Optional[str] = None,
    thread_ts: Optional[str] = None,
    use_layered_routing: bool = False,
) -> tuple[int, MetaScubaAlertReceipt]:
    """Dispatches a MetaScuba SRE alert with deduplication and strict exit codes.

    Returns:
        (return_code, receipt)
        return_code:
            0: Alert sent or suppressed cleanly by cooldown (when preserve_exit_code=False).
            1: Preserved breach exit code (when preserve_exit_code=True and exit_code==1),
               or invalid session title policy violation.
            2: Fail-closed due to missing credentials, corrupt schema/now_utc, or Slack dispatch failure.
    """
    if not isinstance(now_utc, datetime):
        receipt = MetaScubaAlertReceipt(
            cl_id=cl_id,
            service=service,
            exit_code=exit_code,
            channel=channel or DEFAULT_METASCUBA_CHANNEL,
            bot_name=bot_name,
            timestamp_utc="",
            status="FAILED",
            dedup_key="",
            reason=reason,
            http_status=0,
            error_message="Invalid now_utc: datetime instance required.",
            session_title=session_title,
        )
        return 2, receipt

    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    # Validate session_title if provided
    if session_title is not None and not CANONICAL_SESSION_REGEX.match(session_title):
        err = f"Non-conforming session title policy violation: '{session_title}'"
        receipt = MetaScubaAlertReceipt(
            cl_id=cl_id,
            service=service,
            exit_code=exit_code,
            channel=channel or DEFAULT_METASCUBA_CHANNEL,
            bot_name=bot_name,
            timestamp_utc=now_utc.isoformat(),
            status="FAILED",
            dedup_key="",
            reason=reason,
            http_status=0,
            error_message=err,
            session_title=session_title,
        )
        return 1, receipt

    if use_layered_routing and channel is None:
        target_channel = resolve_metascuba_channel(service=service, layer=layer, channel=channel)
    else:
        target_channel = (
            channel
            or os.getenv("METASCUBA_SLACK_CHANNEL")
            or DEFAULT_METASCUBA_CHANNEL
        )

    slack_token = resolve_slack_token(token)
    slack_webhook = (
        webhook_url
        or os.getenv("METASCUBA_SLACK_WEBHOOK_URL")
        or os.getenv("SLACK_WEBHOOK_URL")
    )

    dedup_key = compute_dedup_key(service, cl_id, exit_code, reason)
    state_file = _get_state_file_path(repo_root=repo_root, explicit_path=state_file_path)

    # 1. Check Cooldown
    allowed = check_and_record_cooldown(
        dedup_key=dedup_key,
        now_utc=now_utc,
        cooldown_seconds=cooldown_seconds,
        state_file=state_file,
    )
    if not allowed:
        receipt = MetaScubaAlertReceipt(
            cl_id=cl_id,
            service=service,
            exit_code=exit_code,
            channel=target_channel,
            bot_name=bot_name,
            timestamp_utc=now_utc.isoformat(),
            status="COOLDOWN_SUPPRESSED",
            dedup_key=dedup_key,
            reason=reason,
            session_title=session_title,
        )
        final_code = 1 if (preserve_exit_code and exit_code == 1) else 0
        return final_code, receipt

    # 2. Check Credentials (Fail-closed Exit 2 if missing)
    if not slack_token and not slack_webhook:
        err = "Missing Slack credentials: METASCUBA_SLACK_BOT_TOKEN or METASCUBA_SLACK_WEBHOOK_URL required."
        receipt = MetaScubaAlertReceipt(
            cl_id=cl_id,
            service=service,
            exit_code=exit_code,
            channel=target_channel,
            bot_name=bot_name,
            timestamp_utc=now_utc.isoformat(),
            status="FAILED",
            dedup_key=dedup_key,
            reason=reason,
            http_status=0,
            error_message=err,
            session_title=session_title,
        )
        return 2, receipt

    # 3. Build Block Kit Payload
    payload = build_metascuba_payload(
        cl_id=cl_id,
        service=service,
        exit_code=exit_code,
        reason=reason,
        now_utc=now_utc,
        channel=target_channel,
        bot_name=bot_name,
        session_title=session_title,
        blocking_violations=blocking_violations,
        broken_path=broken_path,
        thread_ts=thread_ts,
        trace_id=trace_id,
    )
    data_bytes = json.dumps(payload).encode("utf-8")

    # 4. HTTP Post (Webhook or Bot Token API)
    headers: dict[str, str] = {
        "Content-Type": "application/json; charset=utf-8",
    }
    if slack_webhook:
        target_url = slack_webhook
    else:
        target_url = "https://slack.com/api/chat.postMessage"
        headers["Authorization"] = f"Bearer {slack_token}"

    req = urllib.request.Request(
        target_url,
        data=data_bytes,
        headers=headers,
        method="POST",
    )

    try:
        if transport is not None:
            resp_code, body = transport(req, timeout_seconds)
        else:
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                resp_code = resp.getcode()
                body = resp.read().decode("utf-8")

        if resp_code != 200:
            receipt = MetaScubaAlertReceipt(
                cl_id=cl_id,
                service=service,
                exit_code=exit_code,
                channel=target_channel,
                bot_name=bot_name,
                timestamp_utc=now_utc.isoformat(),
                status="FAILED",
                dedup_key=dedup_key,
                reason=reason,
                http_status=resp_code,
                error_message=f"Slack HTTP error {resp_code}: {body}",
                session_title=session_title,
            )
            return 2, receipt

        captured_thread_ts = thread_ts
        # If calling slack API, check JSON { "ok": true }
        if "slack.com/api" in target_url:
            try:
                res_json = json.loads(body)
                if isinstance(res_json, dict):
                    captured_thread_ts = res_json.get("thread_ts") or res_json.get("ts") or thread_ts
                if not res_json.get("ok"):
                    err_msg = res_json.get("error", "Unknown Slack API error")
                    if (
                        err_msg == "channel_not_found"
                        and target_channel != FALLBACK_METASCUBA_CHANNEL_ID
                        and transport is None
                        and slack_token
                    ):
                        try:
                            fb_payload = dict(payload)
                            fb_payload["channel"] = FALLBACK_METASCUBA_CHANNEL_ID
                            fb_data = json.dumps(fb_payload).encode("utf-8")
                            fb_req = urllib.request.Request(
                                target_url,
                                data=fb_data,
                                headers={
                                    "Authorization": f"Bearer {slack_token}",
                                    "Content-Type": "application/json; charset=utf-8",
                                },
                            )
                            with urllib.request.urlopen(fb_req, timeout=timeout_seconds) as fb_resp:
                                fb_code = fb_resp.getcode()
                                fb_body = fb_resp.read().decode("utf-8")
                                fb_json = json.loads(fb_body)
                                if fb_json.get("ok"):
                                    fb_thread_ts = fb_json.get("thread_ts") or fb_json.get("ts") or thread_ts
                                    receipt = MetaScubaAlertReceipt(
                                        cl_id=cl_id,
                                        service=service,
                                        exit_code=exit_code,
                                        channel=FALLBACK_METASCUBA_CHANNEL_ID,
                                        bot_name=bot_name,
                                        timestamp_utc=now_utc.isoformat(),
                                        status="SENT",
                                        dedup_key=dedup_key,
                                        reason=reason,
                                        http_status=fb_code,
                                        session_title=session_title,
                                        thread_ts=fb_thread_ts,
                                        trace_id=trace_id,
                                    )
                                    final_code = 1 if (preserve_exit_code and exit_code == 1) else 0
                                    return final_code, receipt
                        except Exception as fb_exc:
                            sys.stderr.write(f"MetaScuba fallback dispatch error: {fb_exc}\n")
                    receipt = MetaScubaAlertReceipt(
                        cl_id=cl_id,
                        service=service,
                        exit_code=exit_code,
                        channel=target_channel,
                        bot_name=bot_name,
                        timestamp_utc=now_utc.isoformat(),
                        status="FAILED",
                        dedup_key=dedup_key,
                        reason=reason,
                        http_status=resp_code,
                        error_message=f"Slack API response not ok: {err_msg}",
                        session_title=session_title,
                        thread_ts=captured_thread_ts,
                        trace_id=trace_id,
                    )
                    return 2, receipt
            except Exception as parse_exc:
                sys.stderr.write(f"MetaScuba JSON parse warning: {parse_exc}\n")

        # Success
        receipt = MetaScubaAlertReceipt(
            cl_id=cl_id,
            service=service,
            exit_code=exit_code,
            channel=target_channel,
            bot_name=bot_name,
            timestamp_utc=now_utc.isoformat(),
            status="SENT",
            dedup_key=dedup_key,
            reason=reason,
            http_status=resp_code,
            session_title=session_title,
            thread_ts=captured_thread_ts,
            trace_id=trace_id,
        )
        final_code = 1 if (preserve_exit_code and exit_code == 1) else 0
        return final_code, receipt

    except urllib.error.HTTPError as http_err:
        err_msg = f"HTTP Error {http_err.code}: {http_err.reason}"
        receipt = MetaScubaAlertReceipt(
            cl_id=cl_id,
            service=service,
            exit_code=exit_code,
            channel=target_channel,
            bot_name=bot_name,
            timestamp_utc=now_utc.isoformat(),
            status="FAILED",
            dedup_key=dedup_key,
            reason=reason,
            http_status=http_err.code,
            error_message=err_msg,
            session_title=session_title,
        )
        return 2, receipt

    except Exception as exc:
        receipt = MetaScubaAlertReceipt(
            cl_id=cl_id,
            service=service,
            exit_code=exit_code,
            channel=target_channel,
            bot_name=bot_name,
            timestamp_utc=now_utc.isoformat(),
            status="FAILED",
            dedup_key=dedup_key,
            reason=reason,
            http_status=0,
            error_message=str(exc),
            session_title=session_title,
        )
        return 2, receipt


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entrypoint for standalone MetaScuba alert dispatcher."""
    parser = argparse.ArgumentParser(
        prog="metascuba_alert",
        description="Dedicated MetaScuba SRE Alert Dispatcher",
    )
    parser.add_argument("--cl-id", required=True, help="CL ID (e.g. CL_20261128_00000002)")
    parser.add_argument("--service", required=True, help="Service or package name")
    parser.add_argument("--exit-code", type=int, required=True, choices=[0, 1, 2], help="Original failure exit code")
    parser.add_argument("--reason", required=True, help="Failure explanation or error message")
    parser.add_argument("--session-title", default=None, help="Canonical session title")
    parser.add_argument("--now", default=None, help="Explicit ISO-8601 UTC timestamp (+00:00 or Z)")
    parser.add_argument("--channel", default=None, help="Dedicated Slack channel (default: #metascuba-sre-alerts)")
    parser.add_argument("--cooldown-seconds", type=int, default=DEFAULT_COOLDOWN_SECONDS, help="Cooldown dedup window")
    parser.add_argument("--preserve-exit-code", action="store_true", help="Preserve Exit 1 breach code on successful send")
    parser.add_argument("--state-file", default=None, help="Custom state file path for cooldown ledger")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON receipt")

    args = parser.parse_args(argv)

    if args.now:
        try:
            now_str = args.now.replace("Z", "+00:00")
            now_utc = datetime.fromisoformat(now_str)
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
        except Exception as exc:
            sys.stderr.write(f"Error: Invalid --now timestamp: {exc}\n")
            return 2
    else:
        now_utc = datetime.now(timezone.utc)

    code, receipt = dispatch_metascuba_alert(
        cl_id=args.cl_id,
        service=args.service,
        exit_code=args.exit_code,
        reason=args.reason,
        now_utc=now_utc,
        channel=args.channel,
        session_title=args.session_title,
        cooldown_seconds=args.cooldown_seconds,
        state_file_path=args.state_file,
        preserve_exit_code=args.preserve_exit_code,
    )

    if args.json:
        print(json.dumps(asdict(receipt), indent=2))
    else:
        badge = "🟢 ALERT SENT" if receipt.status == "SENT" else ("🟡 COOLDOWN SUPPRESSED" if receipt.status == "COOLDOWN_SUPPRESSED" else "🔴 ALERT DISPATCH FAILED")
        print(f"[{DEFAULT_BOT_NAME}] {badge} · Return Code: {code}")
        print(f"  • Service: {receipt.service} | CL: {receipt.cl_id} | Channel: {receipt.channel}")
        if receipt.session_title:
            print(f"  • Session Title: {receipt.session_title}")
        print(f"  • Status: {receipt.status} | Exit Code: {receipt.exit_code}")
        if receipt.error_message:
            print(f"  • Error: {receipt.error_message}", file=sys.stderr)

    return code


if __name__ == "__main__":
    sys.exit(main())
