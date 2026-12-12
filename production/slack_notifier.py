#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""production/slack_notifier.py · SRE Watchdog Alert Dispatcher for FDE-Systems."""

import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

DEFAULT_SLACK_CHANNEL = "C0CBC1TMQM7"  # #meta-scuba-ui-watchdog
DEFAULT_BOT_NAME = "Meta Scuba WatchDog"
CORE_WATCHDOG_CHANNEL = "#meta-scuba-ui-watchdog"
SYSTEM_ERROR_FALLBACK_CHANNEL = "#system-error-alerts"

_CORE_LAYER_IDENTIFIERS = frozenset({
    "core",
    "piper",
    "citc",
    "monarchy",
    "presubmit",
    "infra",
    "production",
    "base",
    "util",
    "scripts",
    "tools",
    "bin",
    "control_plane",
    "control-plane",
    "g3doc",
})

_SERVICE_CHANNEL_MAP = {
    "botmart": "#botmart",
    "whatsapp-bot": "#whatsapp-bot",
    "whatsapp_bot": "#whatsapp-bot",
    "whatsapp": "#whatsapp-bot",
    "portfolio-pulse": "#portfolio-pulse",
    "portfolio": "#portfolio-pulse",
    "vq-orders-watchdog": "#vq-orders-watchdog",
    "vqlake": "#vq-orders-watchdog",
    "vq_orders": "#vq-orders-watchdog",
    "indiamart-error-report": "#indiamart-error-report",
    "indiamart": "#indiamart-error-report",
}


@dataclass(frozen=True)
class SlackPostReceipt:
    ok: bool
    channel: str
    ts: str | None = None
    thread_ts: str | None = None
    trace_id: str | None = None
    error: str | None = None


def _default_repo_root() -> Path:
    try:
        from base.cl import find_repo_root
        return find_repo_root()
    except Exception:
        return Path(__file__).resolve().parent.parent


def _read_repo_slack_config(repo_root: Path | None = None) -> dict[str, Any]:
    """Reads optional Slack routing config from .agents/slack_config.json or .citc/slack_config.json."""
    root = Path(repo_root).resolve() if repo_root else _default_repo_root()
    for rel in (".agents/slack_config.json", ".citc/slack_config.json"):
        cfg_path = root / rel
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception as exc:
                sys.stderr.write(f"WARN: Ignoring corrupt Slack config {cfg_path}: {exc}\n")
    return {}


def _read_keychain_secret(keys: tuple[str, ...]) -> str | None:
    """Reads a secret/config value from macOS Keychain when not running under pytest."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    for key in keys:
        for svc in (key, f"com.fde.piper.{key}"):
            try:
                res = subprocess.run(
                    ["/usr/bin/security", "find-generic-password", "-s", svc, "-w"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip()
            except Exception:
                pass
    return None


def _resolve_slack_token(token: str | None = None) -> str | None:
    """Resolves Slack bot token from explicit arg, env vars, or macOS Keychain."""
    if token is not None:
        return token
    for env_key in (
        "META_SCUBA_SLACK_BOT_TOKEN",
        "METASCUBA_SLACK_BOT_TOKEN",
        "METASCUBA_SLACK_TOKEN",
        "SLACK_BOT_TOKEN",
    ):
        val = os.getenv(env_key)
        if val and val.strip():
            return val.strip()
    return _read_keychain_secret(
        ("META_SCUBA_SLACK_BOT_TOKEN", "METASCUBA_SLACK_TOKEN", "SLACK_BOT_TOKEN")
    )


def resolve_watchdog_channel_id(
    repo_root: Path | None = None,
    preferred_channel: str | None = None,
) -> str:
    """Dynamically resolves watchdog Slack channel ID from repo config, env, Keychain, or default."""
    cfg = _read_repo_slack_config(repo_root)
    channel_ids = cfg.get("channel_ids")
    if isinstance(channel_ids, dict) and preferred_channel:
        mapped = channel_ids.get(preferred_channel)
        if isinstance(mapped, str) and mapped.strip():
            return mapped.strip()
    for cfg_key in ("watchdog_channel_id", "default_channel_id"):
        val = cfg.get(cfg_key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for env_key in (
        "META_SCUBA_SLACK_CHANNEL_ID",
        "METASCUBA_SLACK_CHANNEL_ID",
        "SLACK_WATCHDOG_CHANNEL_ID",
        "SLACK_CHANNEL_ID",
    ):
        val = os.getenv(env_key)
        if val and val.strip():
            return val.strip()
    kc_val = _read_keychain_secret(
        ("META_SCUBA_SLACK_CHANNEL_ID", "METASCUBA_SLACK_CHANNEL_ID", "SLACK_WATCHDOG_CHANNEL_ID")
    )
    if kc_val:
        return kc_val
    return DEFAULT_SLACK_CHANNEL


def _post_chat_message(
    payload: dict[str, object],
    slack_token: str,
    transport: Callable[[urllib.request.Request, float], tuple[int, str]] | None = None,
) -> tuple[bool, dict[str, Any], str | None]:
    """Executes Slack chat.postMessage call and returns (http_ok, parsed_json, error_str)."""
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {slack_token}",
            "Content-Type": "application/json; charset=utf-8",
        },
    )
    if transport is not None:
        status_code, body = transport(req, 10)
        if status_code >= 400:
            return False, {}, f"HTTP {status_code}: {body}"
        return True, json.loads(body), None
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return True, data, None


def resolve_slack_channel(
    layer: str | None = None,
    service: str | None = None,
    channel: str | None = None,
    repo_root: Path | None = None,
) -> str:
    """Resolves layered Slack channel routing for core control-plane vs services."""
    if channel and str(channel).strip():
        return str(channel).strip()

    cfg = _read_repo_slack_config(repo_root) if repo_root else {}
    channel_ids = cfg.get("channel_ids") if isinstance(cfg.get("channel_ids"), dict) else {}

    layer_norm = (layer or "").strip().lower()
    svc_norm = (service or "").strip().lower()
    if svc_norm.startswith("services/"):
        svc_norm = svc_norm[len("services/"):]

    if svc_norm and svc_norm in channel_ids and isinstance(channel_ids[svc_norm], str):
        return channel_ids[svc_norm].strip()

    if layer_norm in _CORE_LAYER_IDENTIFIERS or svc_norm in _CORE_LAYER_IDENTIFIERS:
        return CORE_WATCHDOG_CHANNEL

    if svc_norm in _SERVICE_CHANNEL_MAP:
        return _SERVICE_CHANNEL_MAP[svc_norm]

    if svc_norm or layer_norm == "service":
        return SYSTEM_ERROR_FALLBACK_CHANNEL

    return CORE_WATCHDOG_CHANNEL


def send_slack_alert_with_receipt(
    title: str,
    message: str,
    severity: str = "INFO",
    broken_path: str | None = None,
    canonical_pillar: str | None = None,
    root_cause: str | None = None,
    channel_id: str | None = None,
    token: str | None = None,
    thread_ts: str | None = None,
    trace_id: str | None = None,
    service: str | None = None,
    layer: str | None = None,
    transport: Callable[[urllib.request.Request, float], tuple[int, str]] | None = None,
    repo_root: Path | None = None,
) -> SlackPostReceipt:
    """Dispatches an enriched Block Kit alert with 1-Click Auto-Fix button and returns SlackPostReceipt."""
    if channel_id is not None:
        resolved_channel = channel_id
    elif layer or service:
        resolved_channel = resolve_slack_channel(layer=layer, service=service, repo_root=repo_root)
    else:
        resolved_channel = resolve_watchdog_channel_id(repo_root=repo_root)

    slack_token = _resolve_slack_token(token)
    if not slack_token:
        sys.stderr.write("WARN: No SLACK_BOT_TOKEN or META_SCUBA_SLACK_BOT_TOKEN found in env.\n")
        return SlackPostReceipt(
            ok=False,
            channel=resolved_channel,
            thread_ts=thread_ts,
            trace_id=trace_id,
            error="missing_slack_token",
        )

    status_badge = "🟢" if severity == "INFO" else ("🟡" if severity == "WARN" else "🔴")
    header_text = f"{status_badge} [{DEFAULT_BOT_NAME}] {title}"
    now_ist = datetime.now().strftime("%Y-%m-%d %H:%M:%S IST")

    context_elements = [
        {"type": "mrkdwn", "text": f"🕒 *Time:* `{now_ist}`"},
        {"type": "mrkdwn", "text": "📍 *Repo:* `FDE-Systems`"},
        {"type": "mrkdwn", "text": f"⚡ *Severity:* `{severity}`"},
    ]
    if canonical_pillar:
        context_elements.append({"type": "mrkdwn", "text": f"🏛️ *Pillar:* `{canonical_pillar}`"})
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

    # Diagnostics block if path or root cause provided
    diag_lines = []
    if broken_path:
        diag_lines.append(f"• 📁 *Target Path:* `{broken_path}`")
    if root_cause:
        diag_lines.append(f"• 💥 *Root Cause:* {root_cause}")
    if diag_lines:
        blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "\n".join(diag_lines),
            },
        })

    # Message body
    blocks.append({
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": message[:2000],
        },
    })

    # 1-Click Auto-Fix Interactive Button & Terminal Action (kept as manual fallback)
    if severity in ("WARN", "CRITICAL"):
        button_value: dict[str, str | None] = {"action": "heal", "target": broken_path or "all"}
        if service:
            button_value["service"] = service
        if layer:
            button_value["layer"] = layer
        if trace_id:
            button_value["trace_id"] = trace_id
        if root_cause:
            button_value["root_cause"] = root_cause

        blocks.append({"type": "divider"})
        blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*Autonomous Healer Binding:*\nClick below to trigger the headless self-healing agent, or run via terminal:",
            },
        })
        blocks.append({
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": "🔧 1-Click Auto-Fix & Re-Verify",
                        "emoji": True,
                    },
                    "style": "primary",
                    "action_id": "trigger_fde_healer",
                    "value": json.dumps(button_value),
                }
            ],
        })
        blocks.append({
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "💻 *Terminal Execution Command:* `python3 production/headless_healer.py`",
                }
            ],
        })

    payload: dict[str, object] = {
        "channel": resolved_channel,
        "blocks": blocks,
    }
    if thread_ts:
        payload["thread_ts"] = thread_ts

    try:
        http_ok, data, http_err = _post_chat_message(payload, slack_token, transport=transport)
        if not http_ok:
            sys.stderr.write(f"Failed to post to Slack: {http_err}\n")
            return SlackPostReceipt(
                ok=False,
                channel=resolved_channel,
                thread_ts=thread_ts,
                trace_id=trace_id,
                error=http_err,
            )

        active_channel = resolved_channel
        if not data.get("ok"):
            err_msg = str(data.get("error") or "unknown_slack_error")
            if err_msg == "channel_not_found":
                fallback_channel = resolve_watchdog_channel_id(
                    repo_root=repo_root,
                    preferred_channel=resolved_channel,
                )
                if fallback_channel and fallback_channel != resolved_channel:
                    fb_payload = dict(payload)
                    fb_payload["channel"] = fallback_channel
                    fb_ok, fb_data, fb_err = _post_chat_message(
                        fb_payload, slack_token, transport=transport
                    )
                    if fb_ok and fb_data.get("ok"):
                        resp_ts = fb_data.get("ts")
                        resp_thread_ts = fb_data.get("thread_ts") or resp_ts or thread_ts
                        return SlackPostReceipt(
                            ok=True,
                            channel=fallback_channel,
                            ts=resp_ts,
                            thread_ts=resp_thread_ts,
                            trace_id=trace_id,
                            error=None,
                        )
                    active_channel = fallback_channel
                    err_msg = fb_err or str(fb_data.get("error") or err_msg)
                sys.stderr.write(
                    f"WARN: Slack channel '{resolved_channel}' unavailable ({err_msg}); skipping alert.\n"
                )
                return SlackPostReceipt(
                    ok=False,
                    channel=active_channel,
                    thread_ts=thread_ts,
                    trace_id=trace_id,
                    error=err_msg,
                )

            sys.stderr.write(f"Slack API error: {err_msg}\n")
            return SlackPostReceipt(
                ok=False,
                channel=active_channel,
                thread_ts=thread_ts,
                trace_id=trace_id,
                error=err_msg,
            )

        resp_ts = data.get("ts")
        resp_thread_ts = data.get("thread_ts") or resp_ts or thread_ts
        return SlackPostReceipt(
            ok=True,
            channel=active_channel,
            ts=resp_ts,
            thread_ts=resp_thread_ts,
            trace_id=trace_id,
            error=None,
        )
    except Exception as e:
        sys.stderr.write(f"Failed to post to Slack: {e}\n")
        return SlackPostReceipt(
            ok=False,
            channel=resolved_channel,
            thread_ts=thread_ts,
            trace_id=trace_id,
            error=str(e),
        )


def post_thread_reply(
    channel: str,
    thread_ts: str,
    text: str,
    token: str | None = None,
    trace_id: str | None = None,
    blocks: list[dict] | None = None,
    transport: Callable[[urllib.request.Request, float], tuple[int, str]] | None = None,
    repo_root: Path | None = None,
) -> SlackPostReceipt:
    """Posts a deterministic thread reply to an existing Slack message thread_ts."""
    if not thread_ts:
        sys.stderr.write("ERROR: thread_ts is required for post_thread_reply.\n")
        return SlackPostReceipt(
            ok=False,
            channel=channel,
            thread_ts=None,
            trace_id=trace_id,
            error="missing_thread_ts",
        )

    slack_token = _resolve_slack_token(token)
    if not slack_token:
        sys.stderr.write("WARN: No SLACK_BOT_TOKEN or META_SCUBA_SLACK_BOT_TOKEN found in env.\n")
        return SlackPostReceipt(
            ok=False,
            channel=channel,
            thread_ts=thread_ts,
            trace_id=trace_id,
            error="missing_slack_token",
        )

    payload: dict[str, object] = {
        "channel": channel,
        "thread_ts": thread_ts,
        "text": text,
    }
    if blocks is not None:
        payload["blocks"] = blocks

    try:
        http_ok, data, http_err = _post_chat_message(payload, slack_token, transport=transport)
        if not http_ok:
            sys.stderr.write(f"Failed to post Slack thread reply: {http_err}\n")
            return SlackPostReceipt(
                ok=False,
                channel=channel,
                thread_ts=thread_ts,
                trace_id=trace_id,
                error=http_err,
            )

        active_channel = channel
        if not data.get("ok"):
            err_msg = str(data.get("error") or "unknown_slack_error")
            if err_msg == "channel_not_found":
                fallback_channel = resolve_watchdog_channel_id(
                    repo_root=repo_root,
                    preferred_channel=channel,
                )
                if fallback_channel and fallback_channel != channel:
                    fb_payload = dict(payload)
                    fb_payload["channel"] = fallback_channel
                    fb_ok, fb_data, fb_err = _post_chat_message(
                        fb_payload, slack_token, transport=transport
                    )
                    if fb_ok and fb_data.get("ok"):
                        resp_ts = fb_data.get("ts")
                        resp_thread_ts = fb_data.get("thread_ts") or thread_ts or resp_ts
                        return SlackPostReceipt(
                            ok=True,
                            channel=fallback_channel,
                            ts=resp_ts,
                            thread_ts=resp_thread_ts,
                            trace_id=trace_id,
                            error=None,
                        )
                    active_channel = fallback_channel
                    err_msg = fb_err or str(fb_data.get("error") or err_msg)
                sys.stderr.write(
                    f"WARN: Slack thread channel '{channel}' unavailable ({err_msg}); skipping reply.\n"
                )
                return SlackPostReceipt(
                    ok=False,
                    channel=active_channel,
                    thread_ts=thread_ts,
                    trace_id=trace_id,
                    error=err_msg,
                )

            sys.stderr.write(f"Slack thread reply API error: {err_msg}\n")
            return SlackPostReceipt(
                ok=False,
                channel=active_channel,
                thread_ts=thread_ts,
                trace_id=trace_id,
                error=err_msg,
            )

        resp_ts = data.get("ts")
        resp_thread_ts = data.get("thread_ts") or thread_ts or resp_ts
        return SlackPostReceipt(
            ok=True,
            channel=active_channel,
            ts=resp_ts,
            thread_ts=resp_thread_ts,
            trace_id=trace_id,
            error=None,
        )
    except Exception as e:
        sys.stderr.write(f"Failed to post Slack thread reply: {e}\n")
        return SlackPostReceipt(
            ok=False,
            channel=channel,
            thread_ts=thread_ts,
            trace_id=trace_id,
            error=str(e),
        )


def send_slack_alert(
    title: str,
    message: str,
    severity: str = "INFO",
    broken_path: str | None = None,
    canonical_pillar: str | None = None,
    root_cause: str | None = None,
    channel_id: str | None = None,
    token: str | None = None,
    thread_ts: str | None = None,
    trace_id: str | None = None,
    service: str | None = None,
    layer: str | None = None,
    repo_root: Path | None = None,
) -> bool:
    """Dispatches an enriched Block Kit alert with 1-Click Auto-Fix button."""
    receipt = send_slack_alert_with_receipt(
        title=title,
        message=message,
        severity=severity,
        broken_path=broken_path,
        canonical_pillar=canonical_pillar,
        root_cause=root_cause,
        channel_id=channel_id,
        token=token,
        thread_ts=thread_ts,
        trace_id=trace_id,
        service=service,
        layer=layer,
        repo_root=repo_root,
    )
    return receipt.ok


if __name__ == "__main__":
    success = send_slack_alert(
        title="FDE-Systems Watchdog Online with 1-Click Auto-Fix",
        message="*Watchdog Initialized:* `Meta Scuba WatchDog` is actively monitoring FDE-Systems.\n• *Pre-Commit Gate:* `.git/hooks/pre-commit` active\n• *Compiler:* `buildifier` + `PRESUBMIT.py` active\n• *Self-Healing Agent:* `fde-healer` wired with 1-click binding.",
        severity="INFO",
        canonical_pillar="Pillar 3 (Chromium PRESUBMIT & TAP)",
    )
    sys.exit(0 if success else 1)
