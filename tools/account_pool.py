#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""tools.account_pool: Deterministic 4-Account Pool & 5-Hour Rolling Cooldown State Machine.

Enforces:
- 4 Google AI/AGY account profiles (acct_1 .. acct_4).
- States: READY | ACTIVE | COOLDOWN (5-hour window: now_utc + 5h).
- Subcommands:
  - status: promotes expired COOLDOWN accounts, returns Exit 0 if ACTIVE exists, Exit 1 if active in cooldown/exhausted.
  - exhaust: sets account to COOLDOWN for 5h, atomically selects next READY account, sends MetaScuba alert.
  - activate: sets target READY account to ACTIVE (Exit 0; Exit 1 if target in COOLDOWN).
- Posix Exit Codes:
  - Exit 0: Active account ready.
  - Exit 1: Active account cooling down / exhausted (recommending standby or earliest reset).
  - Exit 2: Corrupt account registry / invalid JSON / fail-closed.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from base.keychain_vault import get_secret
from net.slack_routing import SlackRoutingConfigError, resolve_slack_channel_from_sources
from production.metascuba_alert import (
    MetaScubaAlertReceipt,
    dispatch_metascuba_alert,
)

# Canonical 4 account IDs
CANONICAL_ACCOUNT_IDS: list[str] = ["acct_1", "acct_2", "acct_3", "acct_4"]
DEFAULT_COOLDOWN_HOURS: int = 5
KEYCHAIN_ACCOUNT_PREFIX: str = "com.fde.piper.account_pool."
STATE_FILE_NAME: str = "account_pool.json"
IST_OFFSET = timezone(timedelta(hours=5, minutes=30), name="IST")


@dataclass
class AccountProfile:
    account_id: str
    email: str
    label: str
    state: str  # "READY", "ACTIVE", "COOLDOWN"
    cooldown_until_utc: Optional[str] = None
    last_exhausted_utc: Optional[str] = None
    last_activated_utc: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> AccountProfile:
        return cls(
            account_id=str(data["account_id"]),
            email=str(data.get("email", "")),
            label=str(data.get("label", data["account_id"])),
            state=str(data.get("state", "READY")),
            cooldown_until_utc=data.get("cooldown_until_utc"),
            last_exhausted_utc=data.get("last_exhausted_utc"),
            last_activated_utc=data.get("last_activated_utc"),
        )


@dataclass
class AccountPoolReceipt:
    operation: str
    exit_code: int
    active_account: Optional[Dict[str, Any]]
    accounts: List[Dict[str, Any]]
    recommended_standby: Optional[str] = None
    earliest_reset_utc: Optional[str] = None
    earliest_reset_ist: Optional[str] = None
    meta_alert_status: Optional[str] = None
    message: str = ""
    timestamp_utc: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def atomic_write_json(file_path: Path, data: Dict[str, Any]) -> None:
    """Atomically writes JSON with fsync and secure permissions."""
    file_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, indent=2, sort_keys=True)
    with tempfile.NamedTemporaryFile("w", dir=file_path.parent, delete=False, encoding="utf-8") as tf:
        tf.write(serialized)
        tf.write("\n")
        tf.flush()
        os.fsync(tf.fileno())
        tmp_name = tf.name
    os.replace(tmp_name, file_path)
    try:
        os.chmod(file_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
    except Exception:
        pass


def resolve_account_email(account_id: str, configured_email: str = "") -> str:
    """Resolves email for an account profile, checking Keychain first, then fallback."""
    if configured_email:
        return configured_email
    key = f"{KEYCHAIN_ACCOUNT_PREFIX}{account_id}"
    stored = get_secret(key)
    if stored:
        return stored.strip()
    return f"{account_id}@google.ai"


def get_default_state_file(repo_root: Optional[Path] = None) -> Path:
    """Returns canonical path to .citc/account_pool.json."""
    root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
    citc_dir = root / ".citc"
    return citc_dir / STATE_FILE_NAME


def initialize_default_pool(state_file: Path) -> Dict[str, AccountProfile]:
    """Generates a fresh 4-account default pool state."""
    pool: Dict[str, AccountProfile] = {}
    for i, aid in enumerate(CANONICAL_ACCOUNT_IDS):
        email = resolve_account_email(aid)
        label = f"Google AI Slot {i+1}"
        state = "ACTIVE" if i == 0 else "READY"
        pool[aid] = AccountProfile(
            account_id=aid,
            email=email,
            label=label,
            state=state,
        )
    save_pool_state(state_file, pool)
    return pool


def load_pool_state(state_file: Path) -> Tuple[bool, Dict[str, AccountProfile], str]:
    """Loads and validates account pool state from JSON file.

    Returns:
        (valid, pool_dict, error_message)
    """
    if not state_file.is_file():
        try:
            pool = initialize_default_pool(state_file)
            return True, pool, ""
        except Exception as exc:
            return False, {}, f"FAILED_INIT_DEFAULT_REGISTRY: {exc}"

    try:
        raw_text = state_file.read_text(encoding="utf-8")
        data = json.loads(raw_text)
        if not isinstance(data, dict) or "accounts" not in data:
            return False, {}, "CORRUPT_REGISTRY: Missing 'accounts' root key"

        accounts_data = data["accounts"]
        if not isinstance(accounts_data, dict):
            return False, {}, "CORRUPT_REGISTRY: 'accounts' must be a dict"

        pool: Dict[str, AccountProfile] = {}
        for aid in CANONICAL_ACCOUNT_IDS:
            if aid not in accounts_data:
                return False, {}, f"CORRUPT_REGISTRY: Missing required account {aid}"
            pool[aid] = AccountProfile.from_dict(accounts_data[aid])

        return True, pool, ""
    except Exception as exc:
        return False, {}, f"CORRUPT_REGISTRY_EXCEPTION: {exc}"


def save_pool_state(state_file: Path, pool: Dict[str, AccountProfile]) -> None:
    """Atomically saves account pool state."""
    payload = {
        "schema_version": "1.0.0",
        "accounts": {aid: pool[aid].to_dict() for aid in sorted(pool.keys())},
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    atomic_write_json(state_file, payload)


def format_utc_and_ist(dt: datetime) -> Tuple[str, str]:
    """Formats datetime into UTC and IST strings."""
    utc_dt = dt.astimezone(timezone.utc)
    ist_dt = dt.astimezone(IST_OFFSET)
    return utc_dt.isoformat(), ist_dt.strftime("%Y-%m-%d %H:%M:%S IST")


def refresh_cooldowns(
    pool: Dict[str, AccountProfile],
    now_utc: datetime,
) -> List[str]:
    """Promotes COOLDOWN accounts back to READY if cooldown has elapsed.

    Returns list of account_ids promoted.
    """
    promoted: List[str] = []
    for aid, profile in pool.items():
        if profile.state == "COOLDOWN" and profile.cooldown_until_utc:
            try:
                until_dt = datetime.fromisoformat(profile.cooldown_until_utc.replace("Z", "+00:00"))
                if until_dt <= now_utc:
                    profile.state = "READY"
                    profile.cooldown_until_utc = None
                    promoted.append(aid)
            except Exception:
                pass
    return promoted


def find_earliest_cooldown_reset(
    pool: Dict[str, AccountProfile],
) -> Optional[Tuple[str, datetime]]:
    """Returns (account_id, earliest_reset_datetime) among cooling down accounts."""
    candidates: List[Tuple[str, datetime]] = []
    for aid, profile in pool.items():
        if profile.state == "COOLDOWN" and profile.cooldown_until_utc:
            try:
                until_dt = datetime.fromisoformat(profile.cooldown_until_utc.replace("Z", "+00:00"))
                candidates.append((aid, until_dt))
            except Exception:
                continue
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[1])
    return candidates[0]


def resolve_account_query(pool: Dict[str, AccountProfile], query: str) -> Optional[str]:
    """Resolves account_id from id, alias, or email."""
    q = query.strip().lower()
    if q in pool:
        return q
    if q.isdigit() and f"acct_{q}" in pool:
        return f"acct_{q}"
    if q.startswith("acct") and "_" not in q:
        candidate = f"acct_{q[4:]}"
        if candidate in pool:
            return candidate
    for aid, p in pool.items():
        if p.email.lower() == q or p.label.lower() == q:
            return aid
    return None


def pool_status(
    state_file: Path,
    now_utc: datetime,
) -> AccountPoolReceipt:
    """Evaluates pool status and returns deterministic exit code.

    Exit 0: An ACTIVE account exists and is not in cooldown.
    Exit 1: Active account is cooling down or no account is ACTIVE (recommends standby).
    Exit 2: Corrupt or unreadable registry.
    """
    valid, pool, err = load_pool_state(state_file)
    if not valid:
        return AccountPoolReceipt(
            operation="status",
            exit_code=2,
            active_account=None,
            accounts=[],
            message=err,
            timestamp_utc=now_utc.isoformat(),
        )

    promoted = refresh_cooldowns(pool, now_utc)
    if promoted:
        save_pool_state(state_file, pool)

    active_profile: Optional[AccountProfile] = None
    standby_candidates: List[AccountProfile] = []

    for aid in CANONICAL_ACCOUNT_IDS:
        p = pool[aid]
        if p.state == "ACTIVE":
            active_profile = p
        elif p.state == "READY":
            standby_candidates.append(p)

    accounts_list = [pool[aid].to_dict() for aid in CANONICAL_ACCOUNT_IDS]

    # Case A: Active account is operational
    if active_profile is not None and active_profile.state == "ACTIVE":
        return AccountPoolReceipt(
            operation="status",
            exit_code=0,
            active_account=active_profile.to_dict(),
            accounts=accounts_list,
            recommended_standby=standby_candidates[0].account_id if standby_candidates else None,
            message=f"ACTIVE account '{active_profile.account_id}' ({active_profile.email}) is READY.",
            timestamp_utc=now_utc.isoformat(),
        )

    # Case B: Active account is in cooldown or missing
    earliest = find_earliest_cooldown_reset(pool)
    earliest_utc, earliest_ist = ("", "")
    if earliest:
        earliest_utc, earliest_ist = format_utc_and_ist(earliest[1])

    if standby_candidates:
        rec_id = standby_candidates[0].account_id
        return AccountPoolReceipt(
            operation="status",
            exit_code=1,
            active_account=None,
            accounts=accounts_list,
            recommended_standby=rec_id,
            earliest_reset_utc=earliest_utc,
            earliest_reset_ist=earliest_ist,
            message=f"No active ready account. Standby available: '{rec_id}' ({pool[rec_id].email}). Run activate.",
            timestamp_utc=now_utc.isoformat(),
        )

    return AccountPoolReceipt(
        operation="status",
        exit_code=1,
        active_account=None,
        accounts=accounts_list,
        recommended_standby=None,
        earliest_reset_utc=earliest_utc,
        earliest_reset_ist=earliest_ist,
        message=f"All 4 accounts cooling down. Next reset: {earliest[0] if earliest else 'none'} at {earliest[1].astimezone(IST_OFFSET).strftime('%H:%M IST') if earliest else earliest_ist}.",
        timestamp_utc=now_utc.isoformat(),
    )


def resolve_account_pool_channel(
    channel: Optional[str] = None,
    repo_root: Optional[Path] = None,
    *,
    strict: bool = False,
) -> Optional[str]:
    """Resolves account pool Slack channel from explicit arg, repo config, env, or Keychain."""
    try:
        return resolve_slack_channel_from_sources(
            explicit_channel=channel,
            repo_root=repo_root,
            config_keys=("account_pool_channel_id", "account_pool_channel"),
            channel_map_keys=("account_pool", "tools"),
            env_keys=(
                "ACCOUNT_POOL_SLACK_CHANNEL",
                "METASCUBA_SLACK_CHANNEL_ID",
                "METASCUBA_SLACK_CHANNEL",
                "SLACK_WATCHDOG_CHANNEL_ID",
                "SLACK_CHANNEL_ID",
            ),
            keychain_keys=(
                "ACCOUNT_POOL_SLACK_CHANNEL",
                "METASCUBA_SLACK_CHANNEL",
                "SLACK_WATCHDOG_CHANNEL_ID",
            ),
            strict=strict,
        )
    except SlackRoutingConfigError as exc:
        raise ValueError(str(exc)) from exc


def pool_exhaust(
    state_file: Path,
    account_query: str,
    now_utc: datetime,
    alert_sender: Optional[Callable[..., Tuple[int, MetaScubaAlertReceipt]]] = None,
    channel: Optional[str] = None,
    session_title: Optional[str] = None,
    cooldown_hours: int = DEFAULT_COOLDOWN_HOURS,
    repo_root: Optional[Path] = None,
    require_routing_config: bool = False,
) -> AccountPoolReceipt:
    """Marks target account as COOLDOWN for cooldown_hours, selects next READY standby, and alerts MetaScuba."""
    try:
        resolved_channel = resolve_account_pool_channel(
            channel=channel,
            repo_root=repo_root,
            strict=require_routing_config,
        )
    except ValueError as exc:
        return AccountPoolReceipt(
            operation="exhaust",
            exit_code=2,
            active_account=None,
            accounts=[],
            message=f"INVALID_SLACK_ROUTING_CONFIG: {exc}",
            timestamp_utc=now_utc.isoformat(),
        )

    valid, pool, err = load_pool_state(state_file)
    if not valid:
        return AccountPoolReceipt(
            operation="exhaust",
            exit_code=2,
            active_account=None,
            accounts=[],
            message=err,
            timestamp_utc=now_utc.isoformat(),
        )

    refresh_cooldowns(pool, now_utc)

    target_id = resolve_account_query(pool, account_query)
    if not target_id:
        return AccountPoolReceipt(
            operation="exhaust",
            exit_code=2,
            active_account=None,
            accounts=[pool[aid].to_dict() for aid in CANONICAL_ACCOUNT_IDS],
            message=f"UNKNOWN_ACCOUNT: Could not resolve '{account_query}' among canonical pool",
            timestamp_utc=now_utc.isoformat(),
        )

    target_profile = pool[target_id]
    cooldown_until = now_utc + timedelta(hours=cooldown_hours)
    target_profile.state = "COOLDOWN"
    target_profile.cooldown_until_utc = cooldown_until.isoformat()
    target_profile.last_exhausted_utc = now_utc.isoformat()

    standbys = [pool[aid] for aid in CANONICAL_ACCOUNT_IDS if pool[aid].state == "READY"]
    earliest = find_earliest_cooldown_reset(pool)
    earliest_utc, earliest_ist = ("", "")
    if earliest:
        earliest_utc, earliest_ist = format_utc_and_ist(earliest[1])

    target_until_utc, target_until_ist = format_utc_and_ist(cooldown_until)
    target_hhmm_ist = cooldown_until.astimezone(IST_OFFSET).strftime("%H:%M IST")

    dispatcher = alert_sender or dispatch_metascuba_alert
    alert_status = "NOT_ATTEMPTED"

    if standbys:
        next_standby = standbys[0].account_id
        msg = (
            f"🔄 Account {target_id} ({target_profile.email}) 5h Quota Exhausted "
            f"(resets {target_hhmm_ist}) — Switch AGY/Gemini to {next_standby} ({standbys[0].email}) (READY)"
        )
        reason = msg
        try:
            alert_kwargs: Dict[str, Any] = {
                "cl_id": "ACCOUNT_POOL_EXHAUST",
                "service": "tools",
                "exit_code": 1,
                "reason": reason,
                "now_utc": now_utc,
                "channel": resolved_channel,
                "session_title": session_title or "[tools] Account Pool Quota Rotation",
            }
            if dispatcher is dispatch_metascuba_alert:
                alert_kwargs["use_layered_routing"] = resolved_channel is None
                alert_kwargs["repo_root"] = repo_root
            alert_code, alert_receipt = dispatcher(**alert_kwargs)
            alert_status = alert_receipt.status
        except Exception as exc:
            alert_status = f"DISPATCH_ERROR: {exc}"

        save_pool_state(state_file, pool)

        return AccountPoolReceipt(
            operation="exhaust",
            exit_code=1,
            active_account=None,
            accounts=[pool[aid].to_dict() for aid in CANONICAL_ACCOUNT_IDS],
            recommended_standby=next_standby,
            earliest_reset_utc=target_until_utc,
            earliest_reset_ist=target_until_ist,
            meta_alert_status=alert_status,
            message=msg,
            timestamp_utc=now_utc.isoformat(),
        )

    next_acct_name = earliest[0] if earliest else target_id
    next_hhmm_ist = earliest[1].astimezone(IST_OFFSET).strftime("%H:%M IST") if earliest else target_hhmm_ist
    msg = f"⏳ All 4 Accounts Cooling Down — Next Reset: {next_acct_name} at {next_hhmm_ist}"
    reason = msg
    try:
        alert_kwargs = {
            "cl_id": "ACCOUNT_POOL_ALL_EXHAUSTED",
            "service": "tools",
            "exit_code": 1,
            "reason": reason,
            "now_utc": now_utc,
            "channel": resolved_channel,
            "session_title": session_title or "[tools] Account Pool Global Exhaustion",
        }
        if dispatcher is dispatch_metascuba_alert:
            alert_kwargs["use_layered_routing"] = resolved_channel is None
            alert_kwargs["repo_root"] = repo_root
        alert_code, alert_receipt = dispatcher(**alert_kwargs)
        alert_status = alert_receipt.status
    except Exception as exc:
        alert_status = f"DISPATCH_ERROR: {exc}"

    save_pool_state(state_file, pool)

    return AccountPoolReceipt(
        operation="exhaust",
        exit_code=1,
        active_account=None,
        accounts=[pool[aid].to_dict() for aid in CANONICAL_ACCOUNT_IDS],
        recommended_standby=None,
        earliest_reset_utc=earliest_utc,
        earliest_reset_ist=earliest_ist,
        meta_alert_status=alert_status,
        message=msg,
        timestamp_utc=now_utc.isoformat(),
    )


def pool_activate(
    state_file: Path,
    account_query: str,
    now_utc: datetime,
) -> AccountPoolReceipt:
    """Sets chosen account to ACTIVE.

    Exit 0: Successfully activated target READY account.
    Exit 1: Target account is in COOLDOWN and cannot be activated.
    Exit 2: Corrupt registry or unknown account.
    """
    valid, pool, err = load_pool_state(state_file)
    if not valid:
        return AccountPoolReceipt(
            operation="activate",
            exit_code=2,
            active_account=None,
            accounts=[],
            message=err,
            timestamp_utc=now_utc.isoformat(),
        )

    refresh_cooldowns(pool, now_utc)

    target_id = resolve_account_query(pool, account_query)
    if not target_id:
        return AccountPoolReceipt(
            operation="activate",
            exit_code=2,
            active_account=None,
            accounts=[pool[aid].to_dict() for aid in CANONICAL_ACCOUNT_IDS],
            message=f"UNKNOWN_ACCOUNT: Could not resolve '{account_query}' among canonical pool",
            timestamp_utc=now_utc.isoformat(),
        )

    target_profile = pool[target_id]
    if target_profile.state == "COOLDOWN":
        until_utc, until_ist = ("", "")
        if target_profile.cooldown_until_utc:
            try:
                udt = datetime.fromisoformat(target_profile.cooldown_until_utc.replace("Z", "+00:00"))
                until_utc, until_ist = format_utc_and_ist(udt)
            except Exception:
                pass
        return AccountPoolReceipt(
            operation="activate",
            exit_code=1,
            active_account=None,
            accounts=[pool[aid].to_dict() for aid in CANONICAL_ACCOUNT_IDS],
            recommended_standby=None,
            earliest_reset_utc=until_utc,
            earliest_reset_ist=until_ist,
            message=f"CANNOT_ACTIVATE: Account '{target_id}' is in COOLDOWN until {until_ist}",
            timestamp_utc=now_utc.isoformat(),
        )

    for aid, p in pool.items():
        if p.state == "ACTIVE" and aid != target_id:
            p.state = "READY"

    target_profile.state = "ACTIVE"
    target_profile.last_activated_utc = now_utc.isoformat()
    save_pool_state(state_file, pool)

    return AccountPoolReceipt(
        operation="activate",
        exit_code=0,
        active_account=target_profile.to_dict(),
        accounts=[pool[aid].to_dict() for aid in CANONICAL_ACCOUNT_IDS],
        message=f"Account '{target_id}' ({target_profile.email}) is now ACTIVE.",
        timestamp_utc=now_utc.isoformat(),
    )


def parse_iso_or_now(now_str: Optional[str]) -> datetime:
    """Parses optional ISO-8601 string, enforcing explicit UTC."""
    if now_str:
        clean = now_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def main(argv: Optional[List[str]] = None) -> int:
    """Deterministic CLI entrypoint for account pool manager."""
    parent_parser = argparse.ArgumentParser(add_help=False)
    parent_parser.add_argument("--state-file", default=None, help="Explicit path to account_pool.json")
    parent_parser.add_argument("--repo-root", default=None, help="Monorepo root")
    parent_parser.add_argument("--now", default=None, help="Explicit ISO-8601 UTC timestamp")
    parent_parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    parser = argparse.ArgumentParser(
        prog="account_pool",
        description="Deterministic 4-Account Pool & 5-Hour Rolling Cooldown State Machine",
        parents=[parent_parser],
    )

    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    subparsers.add_parser("status", parents=[parent_parser], help="Query pool status and promote eligible accounts")

    exhaust_p = subparsers.add_parser("exhaust", parents=[parent_parser], help="Exhaust an account into 5-hour cooldown")
    exhaust_p.add_argument("--account", required=True, help="Target account ID or alias (acct_1..4)")
    exhaust_p.add_argument("--channel", default=None, help="Slack alert channel")
    exhaust_p.add_argument("--session-title", default=None, help="Canonical session title")
    exhaust_p.add_argument("--hours", type=int, default=DEFAULT_COOLDOWN_HOURS, help="Cooldown hours (default: 5)")
    exhaust_p.add_argument(
        "--require-routing-config",
        action="store_true",
        help="Fail closed (Exit 2) if Slack routing config or Keychain channel is missing.",
    )

    activate_p = subparsers.add_parser("activate", parents=[parent_parser], help="Activate a READY account")
    activate_p.add_argument("--account", required=True, help="Target account ID or alias (acct_1..4)")

    args = parser.parse_args(argv)

    try:
        now_utc = parse_iso_or_now(args.now)
    except Exception as exc:
        sys.stderr.write(f"Error: Invalid --now timestamp: {exc}\n")
        return 2

    repo_root = Path(args.repo_root).resolve() if args.repo_root else None
    state_file = Path(args.state_file).resolve() if args.state_file else get_default_state_file(repo_root)

    receipt: AccountPoolReceipt
    if args.subcommand == "status":
        receipt = pool_status(state_file=state_file, now_utc=now_utc)
    elif args.subcommand == "exhaust":
        receipt = pool_exhaust(
            state_file=state_file,
            account_query=args.account,
            now_utc=now_utc,
            channel=getattr(args, "channel", None),
            session_title=getattr(args, "session_title", None),
            cooldown_hours=getattr(args, "hours", DEFAULT_COOLDOWN_HOURS),
            repo_root=repo_root,
            require_routing_config=bool(getattr(args, "require_routing_config", False)),
        )
    elif args.subcommand == "activate":
        receipt = pool_activate(
            state_file=state_file,
            account_query=args.account,
            now_utc=now_utc,
        )
    else:
        sys.stderr.write(f"Error: Unknown subcommand {args.subcommand}\n")
        return 2

    if args.json:
        print(json.dumps(receipt.to_dict(), indent=2))
    else:
        badge = "🟢 READY" if receipt.exit_code == 0 else ("🟡 COOLDOWN/ROTATION" if receipt.exit_code == 1 else "🔴 FAIL_CLOSED")
        print(f"[ACCOUNT_POOL] {badge} · Exit Code: {receipt.exit_code}")
        print(f"  • Operation: {receipt.operation} | Timestamp: {receipt.timestamp_utc}")
        print(f"  • Message: {receipt.message}")
        if receipt.active_account:
            print(f"  • Active: {receipt.active_account['account_id']} ({receipt.active_account['email']})")
        if receipt.recommended_standby:
            print(f"  • Recommended Standby: {receipt.recommended_standby}")
        if receipt.earliest_reset_ist:
            print(f"  • Earliest Reset: {receipt.earliest_reset_ist} ({receipt.earliest_reset_utc})")
        if receipt.meta_alert_status:
            print(f"  • MetaScuba Alert: {receipt.meta_alert_status}")

    return receipt.exit_code


if __name__ == "__main__":
    sys.exit(main())
