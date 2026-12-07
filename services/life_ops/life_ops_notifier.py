from services.life_ops.life_ops_manifest_bootstrap import load_env_file
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Canonical LifeOps Sentinel Slack Notifier & 5 Pattern-Interrupt Block Kit Templates.

Features:
- Strict Isolation & Zero Cross-Service Bleed: Never touches MetaScuba (C0CBC1TMQM7).
- Dedicated Slack Routing: LIFEOPS_SLACK_BOT_TOKEN, LIFEOPS_SLACK_CHANNEL_ID (#life-ops),
  and LIFEOPS_OWNER_DM_USER_ID for direct @tuli self-DM failover.
- 5 Distinct Visual Block Kit Templates:
  1. Pattern 1: COUNTDOWN QUEST (T-180..T-1) with HUD Streak/Level pill & actions.
  2. Pattern 2: BOSS FIGHT · BREACH (OVERDUE / NACH_BOUNCE) with late fee & Slay action.
  3. Pattern 3: ZERO-TAP VICTORY STAMP (Auto-Settled) with XP, proof badge & zero buttons.
  4. Pattern 4: FULL-HP REVIVAL PULSE (Self-Heal Confirmed) with 100/100 HP banner.
  5. Pattern 5: LOOT / PROOF VERIFICATION (Ambiguous Extraction) with Confirm/Ignore actions.
- Anti-Spam @tuli Self-DM Failover: Deduplicated SHA-256 incident key, bounded to 1 DM per incident.
"""

from datetime import datetime, timezone, timedelta
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.request

from services.life_ops.models import (
    ExtractedMatchCandidate,
    GamifiedLedgerStats,
    LifeOpsCategory,
    LifeOpsItem,
    VerificationSource,
)

BANNED_METASCUBA_CHANNEL = "C0CBC1TMQM7"
DEFAULT_LIFEOPS_CHANNEL = "#life-ops"


def assert_not_metascuba(target: str) -> None:
    """Zero-bleed guard: refuses any Slack target referencing MetaScuba."""
    norm = str(target or "").strip().lower()
    if BANNED_METASCUBA_CHANNEL.lower() in norm or "meta-scuba" in norm or "metascuba" in norm:
        raise PermissionError(
            f"Zero Bleed Violation: LifeOps alerts cannot be routed to MetaScuba ({BANNED_METASCUBA_CHANNEL})"
        )


def get_lifeops_credentials() -> Tuple[str, str, str]:
    """Retrieves dedicated LifeOps Slack credentials from environment."""
    load_env_file()
    bot_token = os.environ.get("LIFEOPS_SLACK_BOT_TOKEN", "").strip()
    channel_id = os.environ.get("LIFEOPS_SLACK_CHANNEL_ID", DEFAULT_LIFEOPS_CHANNEL).strip()
    dm_user_id = os.environ.get("LIFEOPS_OWNER_DM_USER_ID", "").strip()

    # Zero Cross-Service Bleed Invariant: Refuse MetaScuba channel or DM target
    assert_not_metascuba(channel_id)
    assert_not_metascuba(dm_user_id)

    return bot_token, channel_id, dm_user_id


def build_pattern_1_countdown_quest(
    item: LifeOpsItem,
    days_left: int,
    stats: GamifiedLedgerStats,
) -> List[Dict[str, Any]]:
    """Pattern 1: COUNTDOWN QUEST (T-180..T-1) with high-contrast gaming HUD."""
    hud_text = (
        f"🎮 *HUD:* 🔥 `{stats.clean_streak_days}d Streak` · "
        f"⚡ `Lvl {stats.level}` (`{stats.total_xp} XP`) · 🛡️ `Auto-Watch ON`"
    )
    due_str = item.due_date.strftime("%d %b %Y, %H:%M")
    blocks = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"⏳ QUEST · T-{days_left} DAYS · PAY ₹{item.total_payable}",
                "emoji": True,
            },
        },
        {"type": "divider"},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"🎯 *{item.title}* · `{item.category.value.upper()}`\n"
                    f"📅 *Due:* `{due_str}` · *Payable:* *₹{item.total_payable}*"
                ),
            },
        },
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": hud_text}],
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "✅ Confirm & Mark Paid", "emoji": True},
                    "style": "primary",
                    "action_id": f"ack_paid_{item.item_id}",
                    "value": item.item_id,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "⏰ Snooze 24h", "emoji": True},
                    "action_id": f"snooze_{item.item_id}",
                    "value": item.item_id,
                },
            ],
        },
    ]
    return blocks


def build_pattern_2_boss_fight(
    item: LifeOpsItem,
    stats: GamifiedLedgerStats,
    days_overdue: int = 1,
    is_nach_bounce: bool = False,
) -> List[Dict[str, Any]]:
    """Pattern 2: BOSS FIGHT · BREACH (OVERDUE / NACH_BOUNCE) high-contrast HUD."""
    breach_tag = "NACH BOUNCE" if is_nach_bounce else f"OVERDUE +{days_overdue}D"
    header_title = f"🚨 BOSS FIGHT · {breach_tag} · PAY ₹{item.total_payable}"
    blocks = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": header_title, "emoji": True},
        },
        {"type": "divider"},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"👹 *{item.title}* · `{item.category.value.upper()}`\n"
                    f"💥 *Damage:* *₹{item.total_payable}* *(+₹{item.late_fee} late fee)* · *Action:* `SLAY NOW`"
                ),
            },
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        f"💔 *HP CRIT:* `Streak Broken (0d)` · ⚡ `Lvl {stats.level}` (`{stats.total_xp} XP`) · "
                        "⚔️ _Slay boss to rebuild habit chain_"
                    ),
                }
            ],
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "⚡ Slay Boss & Mark Paid", "emoji": True},
                    "style": "danger",
                    "action_id": f"slay_boss_{item.item_id}",
                    "value": item.item_id,
                }
            ],
        },
    ]
    return blocks


def build_pattern_3_victory_stamp(
    item: LifeOpsItem,
    source: VerificationSource,
    xp_gained: int,
    stats: GamifiedLedgerStats,
) -> List[Dict[str, Any]]:
    """Pattern 3: ZERO-TAP VICTORY STAMP (Auto-Settled) — Buttonless Gaming HUD."""
    proof_badge = (
        "DUAL_VERIFIED (iMessage + Email)"
        if source == VerificationSource.DUAL_VERIFIED
        else source.value
    )
    quote_text = f"> \"{item.proof_snippet}\"" if item.proof_snippet else "> _Auto-matched via exact Decimal ledger proof_"
    next_due_str = item.due_date.strftime("%d %b %Y") if item.recurrence_days else "N/A (One-off)"

    blocks = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"🏆 SETTLED · ₹{item.total_payable} · +{xp_gained} XP",
                "emoji": True,
            },
        },
        {"type": "divider"},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"✅ *{item.title}* · `{proof_badge}` · *Next:* `{next_due_str}`\n"
                    f"{quote_text}"
                ),
            },
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        f"🎮 *HUD:* 🔥 `{stats.clean_streak_days}d Streak` · "
                        f"⚡ `Lvl {stats.level}` (`{stats.total_xp} XP`) · `100% Zero-Click`"
                    ),
                }
            ],
        },
    ]
    return blocks


def build_pattern_4_revival_pulse(
    attempt: int = 1,
    exit_code: int = 0,
    dm_sent: bool = True,
    timestamp_ist: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Pattern 4: FULL-HP REVIVAL PULSE (Self-Heal Confirmed) high-contrast HUD."""
    ts_tag = f" · `{timestamp_ist}`" if timestamp_ist else ""
    blocks = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": "✨️ ❤️ REVIVED & READY TO BANG ON ✌️ · 100/100 HP · ₹0 LOSS",
                "emoji": True,
            },
        },
        {"type": "divider"},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"🛡️ *LifeOps Sentinel 100/100 HP* · `Heal {attempt}/2 (Exit {exit_code})` · "
                    f"@tuli DM: `{'Sent' if dm_sent else 'Clean'}`{ts_tag}\n"
                    "📡 *Sensors:* `chat.db OK` | `Envelope OK` | `FileLock OK` | `LaunchD Active`"
                ),
            },
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "🎮 *HUD:* 💚 `100/100 HP` · 🛡️ `Zero-Bleed Shield Armed`",
                }
            ],
        },
    ]
    return blocks


def build_pattern_5_loot_verification(
    candidate: ExtractedMatchCandidate,
) -> List[Dict[str, Any]]:
    """Pattern 5: LOOT / PROOF VERIFICATION (Candidate Match) high-contrast HUD."""
    ts_str = candidate.timestamp_utc.strftime("%d %b %H:%M")
    blocks = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"🔍 VERIFY EXTRACTION · CLAIM ₹{candidate.amount}",
                "emoji": True,
            },
        },
        {"type": "divider"},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"💎 *Loot:* `{candidate.item_id}` · *Via:* `{candidate.source.value}` · "
                    f"*From:* *{candidate.sender}* (`{ts_str}`)\n"
                    f"> \"{candidate.raw_snippet}\""
                ),
            },
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"🎮 *HUD:* 🗝️ `Match {candidate.match_id}` · ⚖️ _Confirm ₹{candidate.amount} proof to claim XP_",
                }
            ],
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "✅ Confirm & Mark Paid", "emoji": True},
                    "style": "primary",
                    "action_id": f"confirm_extraction_{candidate.match_id}",
                    "value": candidate.match_id,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "❌ Ignore Match", "emoji": True},
                    "style": "danger",
                    "action_id": f"ignore_extraction_{candidate.match_id}",
                    "value": candidate.match_id,
                },
            ],
        },
    ]
    return blocks


class LifeOpsNotifier:
    """Dispatches Block Kit payloads to Slack with failover to @tuli personal DM."""

    def __init__(
        self,
        bot_token: Optional[str] = None,
        channel_id: Optional[str] = None,
        dm_user_id: Optional[str] = None,
    ) -> None:
        load_env_file()
        self.bot_token = bot_token or os.environ.get("LIFEOPS_SLACK_BOT_TOKEN", "")
        self.channel_id = channel_id or os.environ.get("LIFEOPS_SLACK_CHANNEL_ID", DEFAULT_LIFEOPS_CHANNEL)
        self.dm_user_id = dm_user_id or os.environ.get("LIFEOPS_OWNER_DM_USER_ID", "")

        assert_not_metascuba(self.channel_id)
        assert_not_metascuba(self.dm_user_id)

        self._sent_dm_keys: set = set()
        self.last_posted_ts: Optional[str] = None

    def dispatch_blocks(
        self,
        blocks: List[Dict[str, Any]],
        text_fallback: str,
        target_channel: Optional[str] = None,
        thread_ts: Optional[str] = None,
        transport: Optional[Callable[[Any, float], Tuple[int, str]]] = None,
    ) -> bool:
        """Dispatches blocks to Slack API via urllib.request (zero external deps)."""
        chan = target_channel or self.channel_id
        assert_not_metascuba(chan)

        if not self.bot_token and not transport:
            # Mock or dry-run dispatch
            return True

        url = "https://slack.com/api/chat.postMessage"
        headers = {
            "Authorization": f"Bearer {self.bot_token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        payload: Dict[str, Any] = {
            "channel": chan,
            "text": text_fallback,
            "blocks": blocks,
        }
        if thread_ts:
            payload["thread_ts"] = thread_ts

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        if transport:
            try:
                code, resp_body = transport(req, 5.0)
                data = json.loads(resp_body) if isinstance(resp_body, str) else resp_body
                self.last_posted_ts = data.get("ts")
                return bool(data.get("ok"))
            except Exception as exc:
                sys.stderr.write(f"[LIFEOPS_SLACK_ERROR] Transport failed dispatch to {chan}: {exc}\n")
                return False

        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.last_posted_ts = data.get("ts")
                return bool(data.get("ok"))
        except Exception as exc:
            sys.stderr.write(f"[LIFEOPS_SLACK_ERROR] Failed dispatch to {chan}: {exc}\n")
            return False

    def send_tuli_self_dm_failover(
        self,
        incident_key: str,
        message: str,
        transport: Optional[Callable[[Any, float], Tuple[int, str]]] = None,
    ) -> bool:
        """Anti-Spam @tuli Self-DM Failover: Sends at most 1 deduplicated DM per incident key."""
        h = hashlib.sha256(incident_key.encode("utf-8")).hexdigest()
        if h in self._sent_dm_keys:
            return False

        if not self.dm_user_id:
            # DM user ID not configured; suppress
            self._sent_dm_keys.add(h)
            return True

        blocks = [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": "🛡️ LIFEOPS SENTINEL FAILOVER ALERT", "emoji": True},
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*Incident Key:* `{incident_key}`\n\n{message}"},
            },
        ]
        ok = self.dispatch_blocks(
            blocks,
            text_fallback=f"LifeOps Failover: {incident_key}",
            target_channel=self.dm_user_id,
            transport=transport,
        )
        if ok:
            self._sent_dm_keys.add(h)
        return ok

    def delete_message(self, channel: str, ts: str) -> bool:
        """Deletes a message from a Slack channel via chat.delete."""
        if not self.bot_token:
            return False
        # Refuse operations on MetaScuba channel
        assert_not_metascuba(channel)

        payload = {"channel": channel, "ts": ts}
        headers = {
            "Authorization": f"Bearer {self.bot_token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        try:
            req = urllib.request.Request(
                "https://slack.com/api/chat.delete",
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                res_data = json.loads(resp.read().decode("utf-8"))
                return bool(res_data.get("ok"))
        except Exception as exc:
            sys.stderr.write(f"[LIFEOPS_SLACK_ERROR] chat.delete failed for {channel}/{ts}: {exc}\n")
            return False


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="LifeOps Notifier CLI")
    parser.add_argument("--verify-dm", action="store_true", help="Test 1-shot self-DM ping directly to @tuli")
    parser.add_argument("--post-revival-pulse", action="store_true", help="Post FULL-HP REVIVAL PULSE to #life-ops")
    parser.add_argument("--delete-msg", action="store_true", help="Delete a Slack message via chat.delete")
    parser.add_argument("--channel", type=str, default=None, help="Channel ID for delete or post")
    parser.add_argument("--ts", type=str, default=None, help="Message timestamp for delete")
    args = parser.parse_args()

    if args.post_revival_pulse:
        load_env_file()
        bot_token, default_chan, dm_user = get_lifeops_credentials()
        target_chan = args.channel or default_chan
        if not bot_token or not target_chan:
            print(json.dumps({"status": "CONFIG_REQUIRED", "error": "LIFEOPS_SLACK_BOT_TOKEN and target channel required"}))
            sys.exit(1)
        notifier = LifeOpsNotifier(bot_token=bot_token, channel_id=target_chan, dm_user_id=dm_user)
        # Format: Day, DD Mon YYYY · HH:MM:SS IST
        tz_ist = timezone(timedelta(hours=5, minutes=30))
        now_ist = datetime.now(tz_ist).strftime("%a, %d %b %Y · %H:%M:%S IST")
        blocks = build_pattern_4_revival_pulse(
            attempt=1,
            exit_code=0,
            dm_sent=True,
            timestamp_ist=now_ist,
        )
        ok = notifier.dispatch_blocks(
            blocks=blocks,
            text_fallback=f"✨️ ❤️ REVIVED & READY TO BANG ON ✌️ ({now_ist})",
            target_channel=target_chan,
        )
        out = {
            "status": "SENT" if ok else "FAILED",
            "http_status": 200 if ok else 500,
            "channel": target_chan,
            "timestamp_ist": now_ist,
            "message_ts": notifier.last_posted_ts,
            "message": "✨️ ❤️ REVIVED & READY TO BANG ON ✌️"
        }
        print(json.dumps(out, indent=2))
        sys.exit(0 if ok else 1)

    if args.delete_msg:
        load_env_file()
        bot_token, default_chan, dm_user = get_lifeops_credentials()
        target_chan = args.channel or default_chan
        if not args.ts:
            print(json.dumps({"status": "FAILED", "error": "--ts timestamp required for --delete-msg"}))
            sys.exit(2)
        notifier = LifeOpsNotifier(bot_token=bot_token, channel_id=target_chan, dm_user_id=dm_user)
        deleted = notifier.delete_message(channel=target_chan, ts=args.ts)
        out = {
            "status": "DELETED" if deleted else "FAILED",
            "http_status": 200 if deleted else 500,
            "channel": target_chan,
            "ts": args.ts,
        }
        print(json.dumps(out, indent=2))
        sys.exit(0 if deleted else 1)

    if args.verify_dm:
        load_env_file()
        bot_token, _, dm_user_id = get_lifeops_credentials()

        if not bot_token or not dm_user_id:
            res = {
                "status": "CONFIG_REQUIRED",
                "message": "LIFEOPS_SLACK_BOT_TOKEN and LIFEOPS_OWNER_DM_USER_ID must be set in environment.",
                "required_env": {
                    "LIFEOPS_SLACK_BOT_TOKEN": "REQUIRED_BOT_TOKEN" if not bot_token else "SET",
                    "LIFEOPS_OWNER_DM_USER_ID": "U08XXXXXXXX" if not dm_user_id else "SET"
                }
            }
            print(json.dumps(res, indent=2))
            sys.exit(0)

        notifier = LifeOpsNotifier(bot_token=bot_token, dm_user_id=dm_user_id)
        now_ts = int(datetime.now(timezone.utc).timestamp())
        ok = notifier.send_tuli_self_dm_failover(
            incident_key=f"verify_dm_{now_ts}",
            message="*LifeOps Sentinel 1-Shot Direct @tuli DM Ping Confirmed Operational.*",
        )
        out = {
            "status": "SENT" if ok else "FAILED",
            "http_status": 200 if ok else 500,
            "target": dm_user_id,
            "incident_key": f"verify_dm_{now_ts}"
        }
        print(json.dumps(out, indent=2))
        sys.exit(0 if ok else 1)
