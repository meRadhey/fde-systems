"""Inbound Slack Socket Mode listener for Piper Master."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from collections import OrderedDict
from typing import Any, Callable, Optional
from urllib.error import URLError

from base.keychain_vault import get_secret
from net.slack_master import get_master_tokens

ALLOWED_USER_ID = "U0AE2LJRVME"
EXIT_1_SHOUT_CHANNEL = "C0AK4JKSM6K"


class DedupCache:
    """Bounded SHA-256 event deduplication cache."""

    def __init__(self, max_size: int = 1024) -> None:
        self._max_size = max_size
        self._seen: OrderedDict[str, None] = OrderedDict()

    def seen_or_add(self, key: str) -> bool:
        """Returns True if key was already seen; otherwise records it and returns False."""
        if key in self._seen:
            return True
        self._seen[key] = None
        if len(self._seen) > self._max_size:
            self._seen.popitem(last=False)
        return False


_DEFAULT_DEDUP = DedupCache()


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
    reply_fn: Optional[Callable[[str], Any]] = None,
) -> int:
    """Routes authorized Slack commands to bin/piper; rejects unauthorized callers."""
    if not is_authorized_user(user_id):
        return 1
    cmd = command.strip()
    if not cmd:
        return 1
    argv = ["bin/piper"] + cmd.split()
    if runner is not None:
        rc = runner(argv)
        if reply_fn is not None:
            reply_fn(f"Exit {rc}:\n``````")
        return rc
    proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    if reply_fn is not None:
        output = (proc.stdout or proc.stderr or "").strip()[:1500]
        reply_fn(f"Exit {proc.returncode}:\n```{output}```")
    return proc.returncode


def handle_block_action(
    payload: dict[str, Any],
    runner: Optional[Callable[[list[str]], int]] = None,
    dedup: Optional[DedupCache] = None,
    reply_fn: Optional[Callable[[str], Any]] = None,
) -> int:
    """Handles Slack interactive button clicks (block_actions) with auth + dedup."""
    user_id = str((payload.get("user") or {}).get("id", ""))
    actions = payload.get("actions") or []
    if not actions:
        return 1
    action = actions[0]
    action_id = str(action.get("action_id", ""))
    value = str(action.get("value", "")).strip()
    event_id = str(action.get("action_ts") or payload.get("trigger_id") or action_id)

    cmd = "doctor" if action_id == "verify_alert_ground_truth" else (value or action_id)
    cache = dedup if dedup is not None else _DEFAULT_DEDUP
    if cache.seen_or_add(compute_dedup_key(event_id, user_id, cmd)):
        return 0
    return route_piper_command(cmd, user_id, runner=runner, reply_fn=reply_fn)


def handle_app_mention(
    event: dict[str, Any],
    runner: Optional[Callable[[list[str]], int]] = None,
    dedup: Optional[DedupCache] = None,
    reply_fn: Optional[Callable[[str], Any]] = None,
) -> int:
    """Handles @Piper mentions or DM commands with auth + dedup."""
    user_id = str(event.get("user", ""))
    text = str(event.get("text", "")).strip()
    if text.startswith("<@"):
        parts = text.split(maxsplit=1)
        text = parts[1] if len(parts) > 1 else ""
    event_id = str(event.get("client_msg_id") or event.get("ts") or "")
    cache = dedup if dedup is not None else _DEFAULT_DEDUP
    if cache.seen_or_add(compute_dedup_key(event_id, user_id, text)):
        return 0
    return route_piper_command(text, user_id, runner=runner, reply_fn=reply_fn)


def run_socket_mode() -> int:
    """Starts the blocking Slack Socket Mode listener daemon."""
    from slack_sdk.socket_mode import SocketModeClient
    from slack_sdk.socket_mode.request import SocketModeRequest
    from slack_sdk.socket_mode.response import SocketModeResponse
    from slack_sdk.web import WebClient

    master_tokens = get_master_tokens()
    app_token = (
        master_tokens.get("app_token")
        or os.environ.get("LIFEOPS_SLACK_APP_TOKEN")
        or os.environ.get("SLACK_APP_TOKEN")
        or get_secret("SLACK_APP_TOKEN")
    )
    bot_token = (
        master_tokens.get("bot_token")
        or os.environ.get("SLACK_MASTER_BOT_TOKEN")
        or os.environ.get("SLACK_BOT_TOKEN")
        or get_secret("SLACK_BOT_TOKEN")
    )
    if not app_token or not bot_token:
        return 1

    web_client = WebClient(token=bot_token)
    client = SocketModeClient(app_token=app_token, web_client=web_client)

    def _make_reply_fn(channel: Optional[str], thread_ts: Optional[str]) -> Optional[Callable[[str], Any]]:
        if not channel:
            return None

        def _reply(text: str) -> Any:
            return web_client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text)

        return _reply

    def _process(sm_client: SocketModeClient, req: SocketModeRequest) -> None:
        sm_client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
        if req.type == "interactive":
            payload = req.payload or {}
            container = payload.get("container") or {}
            message = payload.get("message") or {}
            channel = (payload.get("channel") or {}).get("id") or container.get("channel_id")
            thread_ts = (
                message.get("thread_ts")
                or message.get("ts")
                or container.get("thread_ts")
                or container.get("message_ts")
            )
            handle_block_action(payload, reply_fn=_make_reply_fn(channel, thread_ts))
        elif req.type == "events_api":
            ev = (req.payload or {}).get("event") or {}
            if ev.get("type") in ("app_mention", "message"):
                channel = ev.get("channel")
                thread_ts = ev.get("thread_ts") or ev.get("ts")
                handle_app_mention(ev, reply_fn=_make_reply_fn(channel, thread_ts))

    client.socket_mode_request_listeners.append(_process)
    while True:
        try:
            client.connect()
            break
        except (OSError, URLError) as exc:
            print(f"[slack_socket_listener] connect failed ({exc}); retrying in 5s", file=sys.stderr)
            time.sleep(5)
    from threading import Event
    Event().wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_socket_mode())
