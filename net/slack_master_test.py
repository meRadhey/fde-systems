"""Hermetic unit tests for net.slack_master."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from net import slack_master
from net.slack_master import (
    ORCHESTRATOR_NAME,
    SlackMasterClient,
    SlackMasterError,
    get_master_tokens,
    resolve_channel_from_config,
)
from net.slack_routing import SlackRoutingConfigError, resolve_slack_api_base


def test_get_master_tokens_returns_centralized_ssot(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_secrets = {
        "SLACK_MASTER_BOT_TOKEN": "bot-ssot-token",
        "SLACK_MASTER_USER_TOKEN": "user-ssot-token",
        "SLACK_MASTER_APP_TOKEN": "app-ssot-token",
    }
    monkeypatch.setattr(slack_master, "get_secret", lambda k: fake_secrets.get(k, ""))
    assert ORCHESTRATOR_NAME == "King 👑 PIPER Orchestrator"
    assert get_master_tokens() == {
        "bot_token": "bot-ssot-token",
        "user_token": "user-ssot-token",
        "app_token": "app-ssot-token",
    }


def test_provision_service_workspace_creates_channel_and_canvas() -> None:
    calls: List[Tuple[str, Dict[str, Any], Dict[str, str]]] = []

    def fake_post(url: str, payload: Dict[str, Any], headers: Dict[str, str]) -> Dict[str, Any]:
        calls.append((url, payload, headers))
        if url.endswith("/conversations.create"):
            return {"ok": True, "channel": {"id": "C12345"}}
        if url.endswith("/conversations.canvases.create"):
            return {"ok": True, "canvas_id": "F99999"}
        raise AssertionError(f"Unexpected URL: {url}")

    client = SlackMasterClient(bot_token="fake-bot-token", user_token="fake-user-token", http_post=fake_post)
    res = client.provision_service_workspace("my_new_service")
    assert res == {"channel_id": "C12345", "channel_name": "my-new-service", "canvas_id": "F99999"}
    assert len(calls) == 2


def test_delete_message_uses_user_token() -> None:
    seen_headers: List[Dict[str, str]] = []

    def fake_post(url: str, payload: Dict[str, Any], headers: Dict[str, str]) -> Dict[str, Any]:
        seen_headers.append(headers)
        return {"ok": True, "ts": payload["ts"]}

    client = SlackMasterClient(bot_token="fake-bot-token", user_token="fake-user-token", http_post=fake_post)
    res = client.delete_message("C12345", "1700000000.000100", as_user=True)
    assert res["ok"] is True
    assert seen_headers[0]["Authorization"] == "Bearer fake-user-token"


def test_rotate_config_token_updates_keychain(monkeypatch: pytest.MonkeyPatch) -> None:
    saved: Dict[str, str] = {}
    monkeypatch.setattr(slack_master, "set_secret", lambda k, v: saved.update({k: v}) or True)

    def fake_post(url: str, payload: Dict[str, Any], headers: Dict[str, str]) -> Dict[str, Any]:
        assert url.endswith("/tooling.tokens.rotate")
        assert payload["refresh_token"] == "fake-refresh-old"
        return {"ok": True, "token": "fake-cfg-new", "refresh_token": "fake-refresh-new"}

    client = SlackMasterClient(refresh_token="fake-refresh-old", http_post=fake_post)
    res = client.rotate_config_token()
    assert res == {"token": "fake-cfg-new", "refresh_token": "fake-refresh-new"}
    assert saved["SLACK_CONFIG_TOKEN"] == "fake-cfg-new"
    assert saved["SLACK_CONFIG_REFRESH_TOKEN"] == "fake-refresh-new"


def test_missing_token_raises_slack_master_error() -> None:
    client = SlackMasterClient(bot_token="", user_token="", http_post=lambda *_a: {"ok": True})
    with pytest.raises(SlackMasterError, match="SLACK_MASTER_BOT_TOKEN"):
        client.post_message("C12345", "hello")


def test_resolve_channel_and_api_base_from_config_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SLACK_API_BASE", raising=False)
    agents_dir = tmp_path / ".agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "slack_config.json").write_text(
        json.dumps(
            {
                "slack_api_base": "https://slack.example.internal/api/",
                "channel_ids": {"botmart": "C0BOTMART1"},
            }
        ),
        encoding="utf-8",
    )
    assert resolve_slack_api_base(repo_root=tmp_path) == "https://slack.example.internal/api"
    assert resolve_channel_from_config("botmart", repo_root=tmp_path) == "C0BOTMART1"

    # Non-HTTPS API endpoint must fail closed
    (agents_dir / "slack_config.json").write_text(
        json.dumps({"slack_api_base": "http://insecure.slack.local/api"}),
        encoding="utf-8",
    )
    with pytest.raises(SlackRoutingConfigError, match="Invalid Slack API base"):
        resolve_slack_api_base(repo_root=tmp_path)

    # Missing routing config for key fails closed
    (agents_dir / "slack_config.json").unlink()
    monkeypatch.setattr("net.slack_routing.get_secret", lambda _k: "")
    with pytest.raises(SlackMasterError, match="Missing Slack channel routing"):
        resolve_channel_from_config("botmart", repo_root=tmp_path)
