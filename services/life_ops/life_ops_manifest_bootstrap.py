# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Canonical Headless Slack App Manifest Provisioner & Auto-Permission Sealer.

Features:
- Headless Manifest Provisioning: Calls apps.manifest.create / apps.manifest.update via SLACK_CONFIG_TOKEN.
- Auto-Permission & Channel Bootstrap: Calls auth.test, conversations.create (#life-ops), resolves @tuli DM.
- Zero-Leak Secret Persistence: Saves to ~/.fde_life_ops/.env (chmod 0600) + updates LaunchDaemon plist.
- Zero Cross-Service Bleed: Explicitly validates zero references to MetaScuba (C0CBC1TMQM7).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse
import urllib.request

from base.trace import traced

LIFEOPS_DIR = Path.home() / ".fde_life_ops"
ENV_FILE = LIFEOPS_DIR / ".env"
MANIFEST_PATH = Path(__file__).resolve().parent / "lifeops_sentinel_manifest.json"
DEFAULT_PULSE_PLIST = Path(__file__).resolve().parent.parent.parent / "production/com.fde.life_ops.pulse.plist"
BANNED_METASCUBA_CHANNEL = "C0CBC1TMQM7"


def load_env_file(env_path: Optional[Path] = None) -> Dict[str, str]:
    """Loads key-value pairs from .env file into environment if not already set."""
    p = env_path or ENV_FILE
    loaded: Dict[str, str] = {}
    if not p.is_file():
        return loaded

    try:
        lines = p.read_text(encoding="utf-8").splitlines()
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            loaded[k] = v
            if k not in os.environ:
                os.environ[k] = v
    except Exception as exc:
        sys.stderr.write(f"[LIFEOPS_BOOTSTRAP] Failed reading env file {p}: {exc}\n")
    return loaded


def save_env_file(secrets: Dict[str, str], env_path: Optional[Path] = None) -> None:
    """Persists secrets into .env file with chmod 0600 permissions."""
    p = env_path or ENV_FILE
    p.parent.mkdir(parents=True, exist_ok=True)

    # Read existing
    existing = load_env_file(p)
    existing.update(secrets)

    lines = [
        "# Google FDE Systems · LifeOps Sentinel Secret Storage",
        f"# Auto-generated at {datetime.now(timezone.utc).isoformat()}",
    ]
    for k, v in sorted(existing.items()):
        lines.append(f"{k}={v}")

    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)  # 0600 permissions


def get_keychain_secret(service: str = "lifeops_slack") -> Dict[str, str]:
    """Retrieves stored credentials from macOS Keychain if available."""
    cmd = ["security", "find-generic-password", "-s", service, "-g"]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode == 0:
        try:
            return json.loads(res.stdout.strip())
        except Exception:
            pass
    return {}


def post_slack_api(
    endpoint: str,
    token: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Performs HTTP POST to Slack Web API using standard library urllib (zero external deps)."""
    url = f"https://slack.com/api/{endpoint}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json; charset=utf-8",
    }
    body = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")

    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@traced(span_name="life_ops.provision_manifest")
def provision_manifest(
    config_token: str,
    manifest_file: Optional[Path] = None,
    app_id: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Provisions or updates LifeOps Sentinel Slack App Manifest via apps.manifest APIs."""
    m_path = manifest_file or MANIFEST_PATH
    if not m_path.is_file():
        return 2, {"ok": False, "error": f"Manifest file not found: {m_path}"}

    manifest_data = json.loads(m_path.read_text(encoding="utf-8"))

    # Assert zero cross-service bleed into manifest
    manifest_str = json.dumps(manifest_data)
    if BANNED_METASCUBA_CHANNEL in manifest_str or "meta-scuba" in manifest_str.lower():
        raise PermissionError(f"Zero Bleed Violation: Manifest cannot reference MetaScuba ({BANNED_METASCUBA_CHANNEL})")

    if app_id:
        endpoint = "apps.manifest.update"
        payload = {"app_id": app_id, "manifest": manifest_data}
    else:
        endpoint = "apps.manifest.create"
        payload = {"manifest": manifest_data}

    res = post_slack_api(endpoint, config_token, payload)
    if res.get("ok"):
        return 0, res
    return 1, res


@traced(span_name="life_ops.bootstrap_auth")
def bootstrap_auth(
    bot_token: Optional[str] = None,
    app_token: Optional[str] = None,
    config_token: Optional[str] = None,
    channel_name: str = "life-ops",
    pulse_plist_path: Optional[Path] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Bootstraps auth identity, creates/joins private channel, and seals secrets into .env & LaunchDaemon."""
    load_env_file()
    bt = bot_token or os.environ.get("LIFEOPS_SLACK_BOT_TOKEN")
    at = app_token or os.environ.get("LIFEOPS_SLACK_APP_TOKEN")
    ct = config_token or os.environ.get("SLACK_CONFIG_TOKEN")

    if not bt:
        return 2, {
            "ok": False,
            "status": "MISSING_TOKENS",
            "error": "LIFEOPS_SLACK_BOT_TOKEN is required in environment or ~/.fde_life_ops/.env",
            "required_env": ["LIFEOPS_SLACK_BOT_TOKEN", "LIFEOPS_SLACK_APP_TOKEN"],
        }

    # 1. Test Auth & Bot Identity
    auth_res = post_slack_api("auth.test", bt)
    if not auth_res.get("ok"):
        return 1, {"ok": False, "status": "AUTH_FAILED", "details": auth_res}

    bot_user_id = auth_res.get("user_id")

    # 2. Resolve / Verify Owner DM User ID (@tuli)
    owner_dm_user_id = os.environ.get("LIFEOPS_OWNER_DM_USER_ID", "").strip()
    if not owner_dm_user_id:
        # Scan users.list for 'tuli' or 'vishal'
        try:
            u_res = post_slack_api("users.list", bt)
            if u_res.get("ok"):
                for m in u_res.get("members", []):
                    u_name = m.get("name", "").lower()
                    u_real = m.get("real_name", "").lower()
                    u_email = m.get("profile", {}).get("email", "").lower()
                    if u_name == "tuli" or "tuli@vanquishnutrition.com" in u_email or "vtuli1990@gmail.com" in u_email:
                        owner_dm_user_id = m.get("id")
                        break
        except Exception:
            pass
    if not owner_dm_user_id:
        owner_dm_user_id = auth_res.get("user_id", "")

    # 3. Create or Resolve Private Channel (conversations.create / conversations.list)
    chan_res = post_slack_api("conversations.create", bt, {"name": channel_name, "is_private": True})
    channel_id = ""
    if chan_res.get("ok"):
        channel_id = chan_res.get("channel", {}).get("id", "")
    elif chan_res.get("error") == "name_taken":
        # Lookup existing channel id
        list_res = post_slack_api("conversations.list", bt, {"types": "public_channel,private_channel"})
        for ch in list_res.get("channels", []):
            if ch.get("name") == channel_name:
                channel_id = ch.get("id")
                break

    if not channel_id:
        channel_id = f"#{channel_name}"

    # 4. Zero Bleed Check
    if channel_id == BANNED_METASCUBA_CHANNEL or "meta-scuba" in channel_id.lower():
        raise PermissionError(f"Zero Bleed Violation: LifeOps channel cannot be MetaScuba ({BANNED_METASCUBA_CHANNEL})")

    # 4b. Auto-Invite @tuli to private channel if resolved and valid channel ID
    invited = False
    if channel_id and not channel_id.startswith("#") and owner_dm_user_id and owner_dm_user_id != bot_user_id:
        try:
            inv_res = post_slack_api("conversations.invite", bt, {"channel": channel_id, "users": owner_dm_user_id})
            invited = bool(inv_res.get("ok") or inv_res.get("error") in ("already_in_channel", "cant_invite_self"))
        except Exception as exc:
            sys.stderr.write(f"[LIFEOPS_BOOTSTRAP] conversations.invite warning: {exc}\n")

    # 5. Persist to ~/.fde_life_ops/.env (chmod 0600)
    persisted_secrets = {
        "LIFEOPS_SLACK_BOT_TOKEN": bt,
        "LIFEOPS_SLACK_CHANNEL_ID": channel_id,
        "LIFEOPS_OWNER_DM_USER_ID": owner_dm_user_id,
    }
    if at:
        persisted_secrets["LIFEOPS_SLACK_APP_TOKEN"] = at
    if ct:
        persisted_secrets["SLACK_CONFIG_TOKEN"] = ct

    save_env_file(persisted_secrets)

    # 6. Update LaunchDaemon plist if specified and exists
    plist_p = pulse_plist_path or DEFAULT_PULSE_PLIST
    if plist_p.is_file():
        try:
            with open(plist_p, "rb") as f:
                p_data = plistlib.load(f)
            env_vars = p_data.get("EnvironmentVariables", {})
            env_vars["LIFEOPS_SLACK_BOT_TOKEN"] = bt
            env_vars["LIFEOPS_SLACK_CHANNEL_ID"] = channel_id
            env_vars["LIFEOPS_OWNER_DM_USER_ID"] = owner_dm_user_id
            if at:
                env_vars["LIFEOPS_SLACK_APP_TOKEN"] = at
            p_data["EnvironmentVariables"] = env_vars
            with open(plist_p, "wb") as f:
                plistlib.dump(p_data, f)
        except Exception as exc:
            sys.stderr.write(f"[LIFEOPS_BOOTSTRAP] Warning: Failed to update plist {plist_p}: {exc}\n")

    return 0, {
        "ok": True,
        "bot_user_id": bot_user_id,
        "channel_id": channel_id,
        "owner_dm_user_id": owner_dm_user_id,
        "persisted_path": str(ENV_FILE),
    }


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for LifeOps Slack App Manifest Provisioner."""
    parser = argparse.ArgumentParser(
        prog="life_ops_manifest_bootstrap",
        description="Google Canonical Headless Slack App Manifest & Auth Provisioner",
    )
    parser.add_argument("--provision-manifest", action="store_true", help="Provision Slack App Manifest via API")
    parser.add_argument("--bootstrap-auth", action="store_true", help="Bootstrap auth, private channel, and seal secrets")
    parser.add_argument("--app-id", type=str, default=None, help="Existing Slack App ID for update")
    parser.add_argument("--config-token", type=str, default=None, help="Slack Config Access Token")
    parser.add_argument("--bot-token", type=str, default=None, help="Slack Bot User Token")
    parser.add_argument("--app-token", type=str, default=None, help="Slack App-level Token")
    parser.add_argument("--channel-name", type=str, default="life-ops", help="Target private channel name")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")

    args = parser.parse_args(argv)
    load_env_file()

    if args.provision_manifest:
        ct = args.config_token or os.environ.get("SLACK_CONFIG_TOKEN")
        if not ct:
            sys.stderr.write("Error: SLACK_CONFIG_TOKEN is required for --provision-manifest\n")
            return 2
        code, res = provision_manifest(config_token=ct, app_id=args.app_id)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"[PROVISION-MANIFEST] Result: {'SUCCESS' if code == 0 else 'FAILED'} · Exit Code: {code}")
        return code

    if args.bootstrap_auth:
        code, res = bootstrap_auth(
            bot_token=args.bot_token,
            app_token=args.app_token,
            config_token=args.config_token,
            channel_name=args.channel_name,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            badge = "🟢 SUCCESS" if code == 0 else "❌ FAILED"
            print(f"[BOOTSTRAP-AUTH] {badge} · Exit Code: {code}")
            if code == 0:
                print(f"  • Bot User: {res.get('bot_user_id')}")
                print(f"  • Channel: {res.get('channel_id')}")
                print(f"  • Owner DM: {res.get('owner_dm_user_id')}")
                print(f"  • Secrets Sealed: {res.get('persisted_path')}")
            else:
                print(f"  • Error: {res.get('error') or res.get('status')}")
        return code

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
