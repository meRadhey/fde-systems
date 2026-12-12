"""Dynamic Slack routing & endpoint resolver backed by repo config, env, and macOS Keychain."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Optional

from base.cl import find_repo_root
from base.keychain_vault import get_secret

SLACK_CONFIG_REL_PATHS: tuple[str, ...] = (".agents/slack_config.json", ".citc/slack_config.json")
DEFAULT_SLACK_API_BASE = "https://slack.com/api"

_CHANNEL_RE = re.compile(r"^(?:[CDG][A-Z0-9]{8,}|#[a-z0-9][a-z0-9._-]{0,79})$")
_USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{8,}$")


class SlackRoutingConfigError(RuntimeError):
    """Raised when Slack routing config or endpoint validation fails closed."""


def _resolve_repo_root(repo_root: Optional[Path] = None) -> Path:
    if repo_root is not None:
        return Path(repo_root).resolve()
    try:
        return find_repo_root()
    except Exception:
        return Path(__file__).resolve().parent.parent


def load_repo_slack_config(repo_root: Optional[Path] = None) -> dict[str, Any]:
    """Loads and validates .agents/slack_config.json or .citc/slack_config.json.

    Raises:
        SlackRoutingConfigError: If an existing config file is unreadable, invalid JSON,
            not a JSON object, or has an invalid `channel_ids` mapping.
    """
    root = _resolve_repo_root(repo_root)
    for rel in SLACK_CONFIG_REL_PATHS:
        cfg_path = root / rel
        if not cfg_path.is_file():
            continue
        try:
            raw = cfg_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            raise SlackRoutingConfigError(f"Invalid Slack routing config at {cfg_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise SlackRoutingConfigError(
                f"Invalid Slack routing config at {cfg_path}: expected JSON object"
            )
        if "channel_ids" in data and not isinstance(data["channel_ids"], dict):
            raise SlackRoutingConfigError(
                f"Invalid Slack routing config at {cfg_path}: 'channel_ids' must be an object"
            )
        return data
    return {}


def validate_slack_channel(value: Any, *, source: str = "routing config") -> str:
    """Validates a Slack channel ID (C/D/G...) or #channel-name."""
    if not isinstance(value, str):
        raise SlackRoutingConfigError(
            f"Invalid Slack channel from {source}: expected string, got {type(value).__name__}"
        )
    cleaned = value.strip()
    if not cleaned or not _CHANNEL_RE.match(cleaned):
        raise SlackRoutingConfigError(f"Invalid Slack channel from {source}: {value!r}")
    return cleaned


def validate_slack_user_id(value: Any, *, source: str = "routing config") -> str:
    """Validates a Slack user ID (U/W...)."""
    if not isinstance(value, str):
        raise SlackRoutingConfigError(
            f"Invalid Slack user ID from {source}: expected string, got {type(value).__name__}"
        )
    cleaned = value.strip()
    if not cleaned or not _USER_ID_RE.match(cleaned):
        raise SlackRoutingConfigError(f"Invalid Slack user ID from {source}: {value!r}")
    return cleaned


def validate_slack_api_base(value: Any, *, source: str = "routing config") -> str:
    """Validates an HTTPS Slack API base endpoint."""
    if not isinstance(value, str):
        raise SlackRoutingConfigError(
            f"Invalid Slack API base from {source}: expected string, got {type(value).__name__}"
        )
    cleaned = value.strip().rstrip("/")
    if not cleaned.startswith("https://") or any(ch.isspace() for ch in cleaned) or len(cleaned) <= len("https://"):
        raise SlackRoutingConfigError(f"Invalid Slack API base from {source}: {value!r}")
    return cleaned


def resolve_slack_channel_from_sources(
    *,
    explicit_channel: Optional[str] = None,
    repo_root: Optional[Path] = None,
    config_keys: tuple[str, ...] = (),
    channel_map_keys: tuple[str, ...] = (),
    env_keys: tuple[str, ...] = (),
    keychain_keys: tuple[str, ...] = (),
    strict: bool = True,
) -> Optional[str]:
    """Resolves a Slack channel from explicit arg -> repo config -> env -> macOS Keychain."""
    if explicit_channel is not None:
        return validate_slack_channel(explicit_channel, source="explicit argument")

    cfg = load_repo_slack_config(repo_root)

    for key in config_keys:
        if key in cfg and cfg[key] is not None:
            return validate_slack_channel(cfg[key], source=f"config.{key}")

    channel_ids = cfg.get("channel_ids") or {}
    for key in channel_map_keys:
        if key in channel_ids and channel_ids[key] is not None:
            return validate_slack_channel(channel_ids[key], source=f"config.channel_ids.{key}")

    for fallback_key in ("watchdog_channel_id", "default_channel_id"):
        if fallback_key in cfg and cfg[fallback_key] is not None:
            return validate_slack_channel(cfg[fallback_key], source=f"config.{fallback_key}")

    for env_key in env_keys:
        if env_key in os.environ and os.environ[env_key] != "":
            return validate_slack_channel(os.environ[env_key], source=f"env.{env_key}")

    for kc_key in keychain_keys:
        secret = get_secret(kc_key)
        if secret:
            return validate_slack_channel(secret, source=f"keychain.{kc_key}")

    if strict:
        raise SlackRoutingConfigError(
            "Missing Slack channel routing in .agents/slack_config.json, .citc/slack_config.json, env, or macOS Keychain"
        )
    return None


def resolve_slack_api_base(repo_root: Optional[Path] = None) -> str:
    """Resolves Slack API base endpoint from repo config, env, Keychain, or default HTTPS endpoint."""
    cfg = load_repo_slack_config(repo_root)
    if "slack_api_base" in cfg and cfg["slack_api_base"] is not None:
        return validate_slack_api_base(cfg["slack_api_base"], source="config.slack_api_base")
    env_val = os.environ.get("SLACK_API_BASE", "")
    if env_val != "":
        return validate_slack_api_base(env_val, source="env.SLACK_API_BASE")
    kc_val = get_secret("SLACK_API_BASE")
    if kc_val:
        return validate_slack_api_base(kc_val, source="keychain.SLACK_API_BASE")
    return DEFAULT_SLACK_API_BASE
