# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Google Canonical LifeOps Invariant Valves, 8-Category Escalation FSM & Rolling Ledger."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import shutil
from typing import Any, Dict, List, Optional, Tuple, Union

from base.audit import AuditLogger
from base.locks import file_lock
from services.life_ops.models import (
    EscalationStatus,
    GamifiedLedgerStats,
    LifeOpsCategory,
    LifeOpsItem,
    ReminderEvent,
    VerificationSource,
)

LEDGER_DIR = Path.home() / ".fde_life_ops"
DEFAULT_LEDGER_PATH = LEDGER_DIR / "ledger.json"


def validate_lifeops_item(item: LifeOpsItem) -> bool:
    """Valve 1: Asserts LifeOpsItem schema contract and mathematical invariants."""
    if not isinstance(item, LifeOpsItem):
        raise TypeError(f"Expected LifeOpsItem instance, got {type(item).__name__}")
    if item.amount < Decimal("0.00") or item.late_fee < Decimal("0.00"):
        raise ValueError(f"Negative currency value forbidden: amount={item.amount}, late_fee={item.late_fee}")
    if item.amount + item.late_fee != item.total_payable:
        raise ValueError(
            f"Mathematical invariant breach: amount ({item.amount}) + late_fee ({item.late_fee}) != total_payable ({item.total_payable})"
        )
    return True


def calculate_due_countdown(
    due_date: datetime,
    current_time: Optional[datetime] = None,
) -> int:
    """Calculates integer countdown days until due_date (negative if overdue)."""
    if current_time is None:
        current_time = datetime.now(timezone.utc)

    due_dt = due_date if due_date.tzinfo else due_date.replace(tzinfo=timezone.utc)
    curr_dt = current_time if current_time.tzinfo else current_time.replace(tzinfo=timezone.utc)

    return (due_dt.date() - curr_dt.date()).days


def evaluate_escalation(
    item: LifeOpsItem,
    current_time: Optional[datetime] = None,
) -> Tuple[EscalationStatus, Optional[str]]:
    """Evaluates category-specific escalation curves across all 8 canonical LifeOps categories."""
    if item.status == EscalationStatus.SETTLED:
        return EscalationStatus.SETTLED, None

    days = calculate_due_countdown(item.due_date, current_time)

    # 1. Overdue is universal across all categories
    if days < 0:
        return EscalationStatus.EXPIRED, "OVERDUE"

    cat = item.category

    # 2. Category-Specific Escalation Curves
    if cat in (LifeOpsCategory.INSURANCE, LifeOpsCategory.TAX):
        # T-30, T-15, then daily from T-7 -> T-1
        if days == 30:
            return EscalationStatus.NOTIFIED, "T-30"
        elif days == 15:
            return EscalationStatus.NOTIFIED, "T-15"
        elif 1 <= days <= 7:
            return EscalationStatus.ESCALATED, f"T-{days}"
        elif days <= 30:
            # Between tiers or awaiting daily window
            return EscalationStatus.PENDING, None
        return EscalationStatus.PENDING, None

    elif cat == LifeOpsCategory.CREDIT_CARD:
        # Dynamic statement pending check
        if item.status == EscalationStatus.STATEMENT_PENDING:
            return EscalationStatus.STATEMENT_PENDING, None
        # Daily from T-7 -> T-3 -> T-1
        if 1 <= days <= 7:
            return EscalationStatus.ESCALATED, f"T-{days}"
        return EscalationStatus.PENDING, None

    elif cat == LifeOpsCategory.EMI_RECURRING:
        # Daily from T-5 -> T-1
        if 1 <= days <= 5:
            return EscalationStatus.ESCALATED, f"T-{days}"
        return EscalationStatus.PENDING, None

    elif cat == LifeOpsCategory.VEHICLE_COMPLIANCE:
        # T-15 once, then daily from T-7 -> T-1
        if days == 15:
            return EscalationStatus.NOTIFIED, "T-15"
        elif 1 <= days <= 7:
            return EscalationStatus.ESCALATED, f"T-{days}"
        return EscalationStatus.PENDING, None

    elif cat == LifeOpsCategory.GOV_ID_RENEWAL:
        # T-180, T-90, T-30 once, then daily from T-7 -> T-1
        if days == 180:
            return EscalationStatus.NOTIFIED, "T-180"
        elif days == 90:
            return EscalationStatus.NOTIFIED, "T-90"
        elif days == 30:
            return EscalationStatus.NOTIFIED, "T-30"
        elif 1 <= days <= 7:
            return EscalationStatus.ESCALATED, f"T-{days}"
        return EscalationStatus.PENDING, None

    elif cat == LifeOpsCategory.HOME_UTILITY:
        # T-60 / T-30 (if rent/lease or long cycle), then daily T-7 -> T-1
        if days in (60, 30):
            return EscalationStatus.NOTIFIED, f"T-{days}"
        elif 1 <= days <= 7:
            return EscalationStatus.ESCALATED, f"T-{days}"
        return EscalationStatus.PENDING, None

    elif cat == LifeOpsCategory.SUBSCRIPTION_TRAP:
        # Daily from T-7 -> T-1 (Cancel or keep decision)
        if 1 <= days <= 7:
            return EscalationStatus.ESCALATED, f"T-{days}"
        return EscalationStatus.PENDING, None

    # Fallback generic curve: T-30, T-15, T-7..T-1
    if days == 30:
        return EscalationStatus.NOTIFIED, "T-30"
    elif days == 15:
        return EscalationStatus.NOTIFIED, "T-15"
    elif 1 <= days <= 7:
        return EscalationStatus.ESCALATED, f"T-{days}"
    return EscalationStatus.PENDING, None


def compute_sha256_dedup_key(item_id: str, due_date: datetime, state: str, ist_date_str: str) -> str:
    """Computes deterministic SHA-256 deduplication key per (item_id, due_date, state, ist_calendar_day)."""
    raw = f"{item_id.strip()}:{due_date.isoformat()}:{state.strip()}:{ist_date_str.strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def generate_reminder_id(item_id: str, tier: str) -> str:
    """Generates deterministic idempotent reminder event ID."""
    clean_item = item_id.strip()
    clean_tier = tier.strip().upper()
    return f"rem:{clean_item}:{clean_tier}"


def rotate_7gen_ledger_snapshots(ledger_file: Path) -> None:
    """Rotates rolling 7-generation .bak.1..7 checksummed snapshots outside ephemeral worktrees."""
    if not ledger_file.is_file():
        return

    # Shift .bak.6 -> .bak.7, down to .bak.1 -> .bak.2
    for i in range(6, 0, -1):
        src = ledger_file.with_suffix(f".json.bak.{i}")
        dst = ledger_file.with_suffix(f".json.bak.{i+1}")
        if src.is_file():
            shutil.copy2(src, dst)

    # Copy current ledger to .bak.1 with sha256 checksum sidecar
    bak1 = ledger_file.with_suffix(".json.bak.1")
    shutil.copy2(ledger_file, bak1)
    content_hash = hashlib.sha256(bak1.read_bytes()).hexdigest()
    bak1_meta = Path(str(bak1) + ".sha256")
    bak1_meta.write_text(content_hash, encoding="utf-8")


class PersistentLedger:
    """FileLock-protected persistent ledger maintaining items, dedup registry, and gamified stats."""

    def __init__(self, ledger_path: Optional[Union[str, Path]] = None) -> None:
        self.path = Path(ledger_path).resolve() if ledger_path else DEFAULT_LEDGER_PATH
        self.lock_path = self.path.with_suffix(".json.lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> Tuple[List[LifeOpsItem], GamifiedLedgerStats, Dict[str, str]]:
        """Loads items, stats, and dedup registry under FileLock."""
        with file_lock(str(self.lock_path)):
            if not self.path.is_file():
                return [], GamifiedLedgerStats(), {}
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                items = [LifeOpsItem.model_validate(x) for x in data.get("items", [])]
                stats = GamifiedLedgerStats.model_validate(data.get("stats", {}))
                dedup = data.get("dedup_registry", {})
                return items, stats, dedup
            except Exception:
                # Attempt restore from .bak.1 if corrupt
                bak1 = self.path.with_suffix(".json.bak.1")
                if bak1.is_file():
                    try:
                        data = json.loads(bak1.read_text(encoding="utf-8"))
                        items = [LifeOpsItem.model_validate(x) for x in data.get("items", [])]
                        stats = GamifiedLedgerStats.model_validate(data.get("stats", {}))
                        dedup = data.get("dedup_registry", {})
                        return items, stats, dedup
                    except Exception:
                        pass
                return [], GamifiedLedgerStats(), {}

    def save(
        self,
        items: List[LifeOpsItem],
        stats: GamifiedLedgerStats,
        dedup_registry: Dict[str, str],
    ) -> None:
        """Atomically saves ledger with rolling 7-gen snapshot under FileLock."""
        with file_lock(str(self.lock_path)):
            rotate_7gen_ledger_snapshots(self.path)
            payload = {
                "updated_at_utc": datetime.now(timezone.utc).isoformat(),
                "stats": stats.model_dump(),
                "items": [i.model_dump(mode="json") for i in items],
                "dedup_registry": dedup_registry,
            }
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
            os.replace(tmp, self.path)


def award_gamified_xp(
    stats: GamifiedLedgerStats,
    source: VerificationSource,
    was_boss_fight: bool = False,
) -> int:
    """Updates XP, level, and clean streak deterministically."""
    if source == VerificationSource.DUAL_VERIFIED:
        xp_gain = 150
    elif source in (VerificationSource.IMESSAGE_ONLY, VerificationSource.EMAIL_ONLY):
        xp_gain = 100
    else:  # MANUAL_CONFIRMED
        xp_gain = 50

    stats.total_xp += xp_gain
    stats.total_settled += 1
    stats.clean_streak_days += 1
    if was_boss_fight:
        stats.boss_fights_slayed += 1
    stats.level = 1 + (stats.total_xp // 500)
    return xp_gain


def break_streak_on_overdue(stats: GamifiedLedgerStats) -> None:
    """Breaks clean streak to 0 upon overdue breach."""
    stats.clean_streak_days = 0


def dedup_and_record_event(
    event: ReminderEvent,
    record_file_path: Union[str, Path],
) -> bool:
    """Valve 2: Single-Writer POSIX file lock and idempotent reminder recording."""
    path = Path(record_file_path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = str(path.with_suffix(path.suffix + ".lock"))

    with file_lock(lock_file):
        existing_ids = set()
        if path.is_file():
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line_str = line.strip()
                    if not line_str:
                        continue
                    try:
                        record = json.loads(line_str)
                        if "event_id" in record:
                            existing_ids.add(record["event_id"])
                    except json.JSONDecodeError:
                        continue

        if event.event_id in existing_ids:
            return False

        with open(path, "a", encoding="utf-8") as f:
            f.write(event.model_dump_json() + "\n")

        audit_path = path.with_name("life_ops_audit.jsonl")
        audit_logger = AuditLogger(audit_path)
        audit_logger.append_entry("REMINDER_DISPATCHED", {
            "event_id": event.event_id,
            "item_id": event.item_id,
            "tier": event.tier,
            "status": str(event.status),
        })
        return True
