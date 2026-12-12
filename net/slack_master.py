"""net.slack_master: Deterministic Slack Master App client backed by macOS Keychain.

Provides zero-human-in-the-loop channel & Canvas board CRUD (create, read, write,
delete), config token rotation (`tooling.tokens.rotate`), and Exit-1 shout helpers.
"""

from __future__ import annotations

import json
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Optional

from base.keychain_vault import get_secret, set_secret
from net.slack_routing import (
    DEFAULT_SLACK_API_BASE,
    SlackRoutingConfigError,
    resolve_slack_api_base,
    resolve_slack_channel_from_sources,
)

ORCHESTRATOR_NAME = "King 👑 PIPER Orchestrator"
SLACK_API_BASE = DEFAULT_SLACK_API_BASE
KEY_BOT_TOKEN = "SLACK_MASTER_BOT_TOKEN"
KEY_USER_TOKEN = "SLACK_MASTER_USER_TOKEN"
KEY_APP_TOKEN = "SLACK_MASTER_APP_TOKEN"
KEY_CONFIG_TOKEN = "SLACK_CONFIG_TOKEN"
KEY_CONFIG_REFRESH_TOKEN = "SLACK_CONFIG_REFRESH_TOKEN"


def get_master_tokens() -> dict[str, str]:
    """Returns centralized King 👑 PIPER Orchestrator Slack tokens from Keychain SSOT."""
    return {
        "bot_token": get_secret(KEY_BOT_TOKEN),
        "user_token": get_secret(KEY_USER_TOKEN),
        "app_token": get_secret(KEY_APP_TOKEN),
    }


class SlackMasterError(RuntimeError):
    """Raised when a Slack Master API call fails or required token is missing."""


def resolve_channel_from_config(
    channel_key: str,
    *,
    repo_root: Optional[Path] = None,
    explicit_channel: Optional[str] = None,
) -> str:
    """Resolves a Slack channel from repo config, env, or Keychain; fails closed if missing."""
    clean_key = channel_key.strip().lower().replace("-", "_")
    upper_key = clean_key.upper()
    try:
        resolved = resolve_slack_channel_from_sources(
            explicit_channel=explicit_channel,
            repo_root=repo_root,
            config_keys=(f"{clean_key}_channel_id", f"{clean_key}_channel"),
            channel_map_keys=(channel_key.strip(), clean_key),
            env_keys=(f"{upper_key}_SLACK_CHANNEL_ID", f"{upper_key}_SLACK_CHANNEL", "SLACK_CHANNEL_ID"),
            keychain_keys=(f"{upper_key}_SLACK_CHANNEL_ID", f"{upper_key}_SLACK_CHANNEL", "SLACK_WATCHDOG_CHANNEL_ID"),
            strict=True,
        )
    except SlackRoutingConfigError as exc:
        raise SlackMasterError(f"Missing Slack channel routing for '{channel_key}': {exc}") from exc
    if not resolved:
        raise SlackMasterError(f"Missing Slack channel routing for '{channel_key}'")
    return resolved


def _default_http_post(
    url: str,
    payload: Dict[str, Any],
    headers: Dict[str, str],
) -> Dict[str, Any]:
    if headers.get("Content-Type") == "application/x-www-form-urlencoded":
        body = urllib.parse.urlencode(payload).encode("utf-8")
        req_headers = dict(headers)
    else:
        body = json.dumps(payload).encode("utf-8")
        req_headers = {"Content-Type": "application/json; charset=utf-8", **headers}
    req = urllib.request.Request(
        url,
        data=body,
        headers=req_headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


class SlackMasterClient:
    """Hermetic-friendly Slack Master App client."""

    def __init__(
        self,
        bot_token: Optional[str] = None,
        user_token: Optional[str] = None,
        config_token: Optional[str] = None,
        refresh_token: Optional[str] = None,
        http_post: Optional[Callable[[str, Dict[str, Any], Dict[str, str]], Dict[str, Any]]] = None,
        repo_root: Optional[Path] = None,
        api_base: Optional[str] = None,
    ) -> None:
        self._bot_token = bot_token if bot_token is not None else get_secret(KEY_BOT_TOKEN)
        self._user_token = user_token if user_token is not None else get_secret(KEY_USER_TOKEN)
        self._config_token = config_token if config_token is not None else get_secret(KEY_CONFIG_TOKEN)
        self._refresh_token = refresh_token if refresh_token is not None else get_secret(KEY_CONFIG_REFRESH_TOKEN)
        self._http_post = http_post or _default_http_post
        if api_base is not None:
            self._api_base = api_base.rstrip("/")
        else:
            try:
                self._api_base = resolve_slack_api_base(repo_root=repo_root)
            except SlackRoutingConfigError as exc:
                raise SlackMasterError(f"Invalid Slack API base configuration: {exc}") from exc

    def _call(self, method: str, payload: Dict[str, Any], use_user_token: bool = False) -> Dict[str, Any]:
        token = self._user_token if use_user_token else self._bot_token
        if not token:
            key_name = KEY_USER_TOKEN if use_user_token else KEY_BOT_TOKEN
            raise SlackMasterError(f"Missing required Keychain secret: {key_name}")
        res = self._http_post(
            f"{self._api_base}/{method}",
            payload,
            {"Authorization": f"Bearer {token}"},
        )
        if not res.get("ok"):
            raise SlackMasterError(f"Slack API {method} failed: {res.get('error', 'unknown_error')}")
        return res

    def rotate_config_token(self) -> Dict[str, str]:
        """Rotates 12h config token via `tooling.tokens.rotate` and seals new pair in Keychain."""
        if not self._refresh_token:
            raise SlackMasterError(f"Missing required Keychain secret: {KEY_CONFIG_REFRESH_TOKEN}")
        res = self._http_post(
            f"{self._api_base}/tooling.tokens.rotate",
            {"refresh_token": self._refresh_token},
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
        if not res.get("ok"):
            raise SlackMasterError(f"tooling.tokens.rotate failed: {res.get('error', 'unknown_error')}")
        new_cfg = res["token"]
        new_ref = res["refresh_token"]
        set_secret(KEY_CONFIG_TOKEN, new_cfg)
        set_secret(KEY_CONFIG_REFRESH_TOKEN, new_ref)
        self._config_token = new_cfg
        self._refresh_token = new_ref
        return {"token": new_cfg, "refresh_token": new_ref}

    def provision_service_workspace(
        self,
        service_name: str,
        is_private: bool = False,
        board_title: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Creates a dedicated Slack channel and attached Canvas board for a service."""
        clean_name = service_name.lower().replace("_", "-").strip("-")
        ch_res = self._call("conversations.create", {"name": clean_name, "is_private": is_private})
        channel_id = ch_res["channel"]["id"]
        title = board_title or f"{clean_name} SRE Board"
        canvas_res = self._call(
            "conversations.canvases.create",
            {
                "channel_id": channel_id,
                "document_content": {
                    "type": "markdown",
                    "markdown": f"# {title}\n\nDedicated SRE & conversational board for `{clean_name}`.",
                },
            },
        )
        return {"channel_id": channel_id, "channel_name": clean_name, "canvas_id": canvas_res.get("canvas_id")}

    def post_message(self, channel_id: str, text: str, thread_ts: Optional[str] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"channel": channel_id, "text": text}
        if thread_ts:
            payload["thread_ts"] = thread_ts
        return self._call("chat.postMessage", payload)

    def read_history(self, channel_id: str, limit: int = 20) -> list[Dict[str, Any]]:
        res = self._call("conversations.history", {"channel": channel_id, "limit": limit})
        return res.get("messages", [])

    def delete_message(self, channel_id: str, ts: str, as_user: bool = True) -> Dict[str, Any]:
        """Deletes a message; uses User Token (`xoxp`) by default so any message can be deleted."""
        return self._call("chat.delete", {"channel": channel_id, "ts": ts}, use_user_token=as_user)

    def delete_canvas(self, canvas_id: str) -> Dict[str, Any]:
        return self._call("canvases.delete", {"canvas_id": canvas_id})
