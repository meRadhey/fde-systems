"""
SLA Watchdog and Statutory Timeline Monitor for IDFC Dispute Engine.
Monitors the ~84-day timeline, Citizen's Charter 15-day closure TAT,
RB-IOS 30-day resolution window, and active bank hold timers.
Pushes proactive Slack Block-Kit alerts when SLAs breach or drafts fail.
"""

from __future__ import annotations
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from base.trace import traced
except ImportError:
    def traced(span_name: Optional[str] = None):
        def decorator(fn):
            return fn
        return decorator

from services.idfc_dispute.slack_alerter import dispatch_slack_alert
from services.idfc_dispute.slo_budget import (
    IDFCDisputeSLOBudgetEnforcer,
    SLOBudgetReport,
)


GENESIS_CLOSURE_DATE = date(2026, 8, 31)
STATUTORY_GRIEVANCE_DATE = date(2026, 9, 18)
BANK_HOLD_UNTIL_DATE = date(2026, 12, 2)
IST = timezone(timedelta(hours=5, minutes=30))
BANK_HOLD_DEADLINE_IST = datetime(2026, 12, 2, 23, 59, 59, tzinfo=IST)
STATUTORY_PENALTY_DAILY_PAISE = 500000
VALID_DISPATCH_MODES = frozenset({"dry_run", "live", "submit"})


def _normalize_utc(dt: datetime) -> datetime:
    if not isinstance(dt, datetime):
        raise TypeError(f"now_utc must be a datetime instance, got {type(dt).__name__}")
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_optional_iso(raw: Optional[str]) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return _normalize_utc(parsed)
    except ValueError:
        return None


class SLAWatchdog:
    """Evaluates dispute timeline timers and triggers proactive Slack alerts."""

    def __init__(self, repo_root: Optional[Path] = None):
        self.repo_root = repo_root or Path(__file__).resolve().parent.parent.parent
        base_dir = Path(__file__).resolve().parent
        trunk_dir = base_dir.parents[3] / "services" / "idfc_dispute" if base_dir.parents[1].name.startswith("stream_") else None

        def _resolve_ro(name: str) -> Path:
            p = self.repo_root / "services/idfc_dispute" / name
            if not p.is_file() and trunk_dir is not None and (trunk_dir / name).is_file():
                return trunk_dir / name
            return p

        self.facts_path = _resolve_ro("case_facts.json")
        self.fsm_state_path = _resolve_ro("dispute_fsm_state.json")
        self.schedule_path = _resolve_ro("fight_schedule.json")
        self.slo_path = _resolve_ro("slo.json")
        self.case_facts = self._load_json(self.facts_path)
        self.fsm_state = self._load_json(self.fsm_state_path)
        self.fight_schedule = self._load_json(self.schedule_path)

    def _load_json(self, path: Path) -> Dict[str, Any]:
        if path.is_file():
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}

    def _resolve_escalation_phase(self, ist_dt: datetime, hold_active: bool) -> Dict[str, Any]:
        phases = self.fight_schedule.get("phases", [])
        milestones: List[Dict[str, Any]] = []
        for phase in phases:
            ts_raw = phase.get("target_timestamp_ist")
            ts_parsed = _parse_optional_iso(ts_raw)
            if ts_parsed is not None:
                milestones.append({
                    "phase_id": phase.get("phase_id", "UNKNOWN"),
                    "title": phase.get("title", ""),
                    "target_ist": ts_parsed.astimezone(IST),
                    "actions": phase.get("actions", []),
                })
        milestones.sort(key=lambda m: m["target_ist"])

        if hold_active:
            next_ms = milestones[0] if milestones else None
            hours_to_next = (
                round((next_ms["target_ist"] - ist_dt).total_seconds() / 3600.0, 2)
                if next_ms is not None else None
            )
            return {
                "phases_count": len(phases),
                "current_phase": "PHASE_CURRENT_HOLD_FIRE",
                "escalation_tier": "HOLD_FIRE",
                "next_milestone": next_ms["phase_id"] if next_ms else None,
                "hours_to_next_milestone": hours_to_next,
                "recommended_actions": [],
            }

        active_ms = milestones[0] if milestones else None
        next_ms = None
        for idx, ms in enumerate(milestones):
            if ist_dt >= ms["target_ist"]:
                active_ms = ms
                next_ms = milestones[idx + 1] if idx + 1 < len(milestones) else None
            elif next_ms is None:
                next_ms = ms
                break

        current_phase = active_ms["phase_id"] if active_ms else "MILESTONE_1_CLAUSE_15_EXECUTION"
        tier_map = {
            "MILESTONE_1_CLAUSE_15_EXECUTION": "CLAUSE_15_READY",
            "MILESTONE_2_CRPC_ESCALATION": "CRPC_APPELLATE_ESCALATION",
            "MILESTONE_3_CICRA_AUDIT": "CICRA_DAMAGES_AUDIT",
        }
        hours_to_next = (
            round((next_ms["target_ist"] - ist_dt).total_seconds() / 3600.0, 2)
            if next_ms is not None else None
        )
        return {
            "phases_count": len(phases),
            "current_phase": current_phase,
            "escalation_tier": tier_map.get(current_phase, "CLAUSE_15_READY"),
            "next_milestone": next_ms["phase_id"] if next_ms else None,
            "hours_to_next_milestone": hours_to_next,
            "recommended_actions": active_ms["actions"] if active_ms else [],
        }

    @traced("idfc_dispute.sla_watchdog.check_daemon_conflict")
    def check_daemon_conflict(self) -> Dict[str, Any]:
        """Checks for legacy external com.vanquiish.idfc.sentinel.plist without mutating outside repo."""
        external_plist = Path.home() / "Library/LaunchAgents/com.vanquiish.idfc.sentinel.plist"
        conflict_detected = external_plist.is_file()
        return {
            "conflict_detected": conflict_detected,
            "target_plist": str(external_plist),
            "status": "EXTERNAL_DAEMON_CONFLICT" if conflict_detected else "NO_CONFLICT",
            "warning": (
                "Conflicting external LaunchAgent detected: com.vanquiish.idfc.sentinel.plist. "
                "Ensure only Piper internal SLA watchdog is authoritative."
                if conflict_detected else ""
            )
        }

    @traced("idfc_dispute.sla_watchdog.evaluate")
    def evaluate_sla(self, now_utc: datetime) -> Dict[str, Any]:
        """Calculates exact timeline metrics and SLA statuses."""
        utc_dt = _normalize_utc(now_utc)
        ist_dt = utc_dt.astimezone(IST)
        current_date = utc_dt.date()
        if current_date < GENESIS_CLOSURE_DATE:
            raise ValueError(
                f"Evaluation date {current_date.isoformat()} precedes genesis closure date "
                f"{GENESIS_CLOSURE_DATE.isoformat()}"
            )

        days_elapsed = (current_date - GENESIS_CLOSURE_DATE).days
        grievance_days = (current_date - STATUTORY_GRIEVANCE_DATE).days

        # 1. Citizen's Charter (15-day standard closure TAT)
        citizen_charter_breach_days = max(0, days_elapsed - 15)
        citizen_charter_breach_pct = round((days_elapsed / 15.0) * 100.0, 1)

        # 2. RB-IOS Clause 10 (30-day statutory bank redressal TAT)
        rb_ios_tat_expired = (grievance_days > 30)
        statutory_overdue_days = max(0, grievance_days - 30)
        accrued_penalty_paise = statutory_overdue_days * STATUTORY_PENALTY_DAILY_PAISE

        # 3. Bank 72-hour administrative review SLA
        max_sla_hours = int(self.fsm_state.get("max_sla_hours", 72))
        latest_ack_dt = _parse_optional_iso(self.fsm_state.get("bank_latest_crm_ack_at"))
        hours_since_latest_ack = (
            round((utc_dt - latest_ack_dt).total_seconds() / 3600.0, 2)
            if latest_ack_dt is not None else None
        )
        bank_72h_sla_breached = (days_elapsed >= 78) or (
            hours_since_latest_ack is not None and hours_since_latest_ack >= max_sla_hours
        )

        # 4. Bank Case 1173794506 hold status (Hold-Fire enforced through 02-Dec-2026 23:59:59 IST)
        hold_active = (ist_dt <= BANK_HOLD_DEADLINE_IST)
        seconds_to_hold_expiry = int((BANK_HOLD_DEADLINE_IST - ist_dt).total_seconds())
        days_to_hold_expiry = (BANK_HOLD_UNTIL_DATE - ist_dt.date()).days
        schedule_status = self._resolve_escalation_phase(ist_dt, hold_active)

        return {
            "evaluation_time_utc": utc_dt.isoformat(),
            "evaluation_time_ist": ist_dt.isoformat(),
            "days_elapsed_since_closure": days_elapsed,
            "citizen_charter": {
                "standard_tat_days": 15,
                "elapsed_days": days_elapsed,
                "breach_days": citizen_charter_breach_days,
                "delay_percent": citizen_charter_breach_pct,
                "status": "CRITICAL_BREACH" if citizen_charter_breach_days > 0 else "OK",
            },
            "rb_ios_clause_10": {
                "statutory_tat_days": 30,
                "grievance_days_elapsed": grievance_days,
                "overdue_days": statutory_overdue_days,
                "accrued_statutory_penalty_paise": accrued_penalty_paise,
                "expired": rb_ios_tat_expired,
                "status": "STATUTORY_WINDOW_EXPIRED" if rb_ios_tat_expired else "ACTIVE",
            },
            "bank_administrative_sla": {
                "max_sla_hours": max_sla_hours,
                "hours_since_latest_crm_ack": hours_since_latest_ack,
                "breached": bank_72h_sla_breached,
                "status": "SLA_DEFAULT_TRIGGERED" if bank_72h_sla_breached else "ACTIVE",
            },
            "bank_case_hold": {
                "case_number": "1173794506",
                "held_until": BANK_HOLD_UNTIL_DATE.isoformat(),
                "held_until_ist": BANK_HOLD_DEADLINE_IST.isoformat(),
                "hold_active": hold_active,
                "days_remaining": days_to_hold_expiry,
                "seconds_remaining": seconds_to_hold_expiry,
                "status": "HOLD_ACTIVE_PRE_DEADLINE" if hold_active else "HOLD_EXPIRED_ESCALATE_NOW",
            },
            "daemon_conflict": self.check_daemon_conflict(),
            "fight_schedule": schedule_status,
            "current_fsm_state": self.fsm_state.get("current_state", "UNKNOWN"),
        }

    @traced("idfc_dispute.sla_watchdog.can_dispatch_escalation")
    def can_dispatch_escalation(self, now_utc: datetime) -> Dict[str, Any]:
        """Hard deterministic Hold-Fire guard preventing premature escalations before 02-Dec 23:59:59 IST."""
        metrics = self.evaluate_sla(now_utc)
        hold = metrics["bank_case_hold"]
        schedule = metrics["fight_schedule"]
        allowed = not hold["hold_active"]
        reason = (
            f"Hold-Fire cleared; ready for {schedule['current_phase']}"
            if allowed
            else f"Hold-Fire active until {hold['held_until_ist']} ({hold['seconds_remaining']}s remaining)"
        )
        return {
            "allowed": allowed,
            "hold_active": hold["hold_active"],
            "current_phase": schedule["current_phase"],
            "escalation_tier": schedule["escalation_tier"],
            "seconds_remaining": hold["seconds_remaining"],
            "reason": reason,
        }

    @traced("idfc_dispute.sla_watchdog.audit_and_alert")
    def audit_and_alert(
        self,
        now_utc: datetime,
        mode: str = "dry_run",
        *,
        slo_enforcer: Optional[IDFCDisputeSLOBudgetEnforcer] = None,
        channel: Optional[str] = None,
        slack_client: Optional[Any] = None,
        http_post: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Runs SLA evaluation and pushes proactive Slack Block-Kit alert."""
        if mode not in VALID_DISPATCH_MODES:
            raise ValueError(f"Invalid dispatch mode '{mode}'; expected one of {sorted(VALID_DISPATCH_MODES)}")
        utc_dt = _normalize_utc(now_utc)
        metrics = self.evaluate_sla(utc_dt)
        days = metrics["days_elapsed_since_closure"]
        cc = metrics["citizen_charter"]
        hold = metrics["bank_case_hold"]
        conflict = metrics["daemon_conflict"]["conflict_detected"]
        slo_report = slo_enforcer.evaluate() if slo_enforcer is not None else None
        slo_breached = slo_report is not None and not slo_report.compliant

        if not hold["hold_active"] or conflict or slo_breached:
            severity = "DANGER"
        elif cc["status"] == "CRITICAL_BREACH":
            severity = "WARNING"
        else:
            severity = "INFO"

        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": f"⚖️ IDFC Dispute SLA Watchdog ({days} Days Elapsed)",
                    "emoji": True,
                },
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Account:* `10265860663`"},
                    {"type": "mrkdwn", "text": f"*Disputed Fee:* `₹52,286.00`"},
                    {"type": "mrkdwn", "text": f"*Citizen Charter Delay:* `{cc['delay_percent']}%` ({days}d vs 15d)"},
                    {"type": "mrkdwn", "text": f"*Current FSM State:* `{metrics['current_fsm_state']}`"},
                    {"type": "mrkdwn", "text": f"*Bank Case #:* `{hold['case_number']}` (Unilateral Bank Stall)"},
                    {"type": "mrkdwn", "text": f"*Net Balance Demanded:* `₹0.00` (100% Waiver)"},
                ],
            },
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": f"📍 *Statutory Leverage:* RB-IOS Clause 15 Non-Compliance | KFS Para 8 Zero-Liability | Section 10 ICA Void Ab Initio",
                    }
                ],
            },
        ]

        receipt = dispatch_slack_alert(
            title=f"IDFC Dispute SLA Audit: Day {days} Timeline Alert",
            blocks=blocks,
            severity=severity,
            now_utc=utc_dt,
            mode=mode,
            repo_root=self.repo_root,
            channel=channel,
            slack_client=slack_client,
            http_post=http_post,
        )
        if slo_report is not None:
            receipt["slo_report"] = slo_report.model_dump(mode="json")
            receipt["exit_code"] = slo_report.exit_code
        return receipt

    @traced("idfc_dispute.sla_watchdog.notify_slo_breach")
    def notify_slo_breach(
        self,
        report: SLOBudgetReport,
        now_utc: Optional[datetime] = None,
        mode: str = "dry_run",
        channel: Optional[str] = None,
        slack_client: Optional[Any] = None,
        http_post: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Dispatches fail-closed Slack alert when services/idfc_dispute/slo.json is breached."""
        if mode not in VALID_DISPATCH_MODES:
            raise ValueError(f"Invalid dispatch mode '{mode}'; expected one of {sorted(VALID_DISPATCH_MODES)}")
        utc_dt = _normalize_utc(now_utc or datetime.now(timezone.utc))
        breach_lines = [
            f"• {ev.name}: {ev.achieved_percent}% < {ev.target_percent}% (bad={ev.bad_events}/{ev.total_events})"
            for ev in report.evaluations
            if not ev.within_budget
        ]
        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "🚨 IDFC Dispute SLO Budget Breach (Exit 1)",
                    "emoji": True,
                },
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "*Breached SLO Targets:*\n"
                    + ("\n".join(breach_lines) if breach_lines else ", ".join(report.breached_slos)),
                },
            },
        ]
        return dispatch_slack_alert(
            title="IDFC Dispute SLO Budget Breach (Exit 1)",
            blocks=blocks,
            severity="DANGER",
            now_utc=utc_dt,
            mode=mode,
            repo_root=self.repo_root,
            channel=channel,
            slack_client=slack_client,
            http_post=http_post,
        )

    @traced("idfc_dispute.sla_watchdog.evaluate_slo_budget")
    def evaluate_slo_budget(
        self,
        slo_enforcer: Optional[IDFCDisputeSLOBudgetEnforcer] = None,
        *,
        slo_path: Optional[Path] = None,
        ledger_lineage_ok: Optional[bool] = None,
        math_identity_ok: Optional[bool] = None,
        forensic_gate_ok: Optional[bool] = None,
        now_utc: Optional[datetime] = None,
        alert_on_breach: bool = True,
        mode: str = "dry_run",
        channel: Optional[str] = None,
        slack_client: Optional[Any] = None,
        http_post: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Evaluates services/idfc_dispute/slo.json fail-closed (Exit 1 + Slack alert on breach)."""
        if mode not in VALID_DISPATCH_MODES:
            raise ValueError(f"Invalid dispatch mode '{mode}'; expected one of {sorted(VALID_DISPATCH_MODES)}")
        utc_dt = _normalize_utc(now_utc or datetime.now(timezone.utc))

        try:
            if slo_enforcer is not None:
                active_slo = slo_enforcer
            else:
                target_path = slo_path if slo_path is not None else (self.slo_path if self.slo_path.is_file() else None)
                active_slo = IDFCDisputeSLOBudgetEnforcer(slo_path=target_path)
        except Exception as exc:
            alert_res = None
            if alert_on_breach:
                alert_res = dispatch_slack_alert(
                    title="IDFC Dispute SLO Spec Error (Exit 1)",
                    blocks=[{
                        "type": "section",
                        "text": {"type": "mrkdwn", "text": f"*SLO Spec Load Failure:* `{exc}`"},
                    }],
                    severity="DANGER",
                    now_utc=utc_dt,
                    mode=mode,
                    repo_root=self.repo_root,
                    channel=channel,
                    slack_client=slack_client,
                    http_post=http_post,
                )
            return {
                "exit_code": 1,
                "compliant": False,
                "error": str(exc),
                "slo_report": None,
                "alert": alert_res,
            }

        if ledger_lineage_ok is not None:
            active_slo.record_ledger_lineage_integrity(ledger_lineage_ok)
        if math_identity_ok is not None:
            active_slo.record_mathematical_identity(math_identity_ok)
        elif slo_enforcer is None and self.case_facts:
            residual = self.case_facts.get("residual_demand_paise")
            if residual is not None:
                active_slo.record_mathematical_identity(int(residual) == 2616800)
        if forensic_gate_ok is not None:
            active_slo.record_forensic_gate_pass(forensic_gate_ok)

        report = active_slo.evaluate()
        alert_res: Optional[Dict[str, Any]] = None
        if not report.compliant and alert_on_breach:
            alert_res = self.notify_slo_breach(
                report,
                now_utc=utc_dt,
                mode=mode,
                channel=channel,
                slack_client=slack_client,
                http_post=http_post,
            )

        return {
            "exit_code": report.exit_code,
            "compliant": report.compliant,
            "slo_report": report.model_dump(mode="json"),
            "alert": alert_res,
        }

    @traced("idfc_dispute.sla_watchdog.notify_draft_failure")
    def notify_draft_failure(
        self,
        reason: str,
        violations: List[str],
        now_utc: datetime,
        mode: str = "dry_run",
    ) -> Dict[str, Any]:
        """Dispatches an alert when legal draft compilation fails a validation gate."""
        if mode not in VALID_DISPATCH_MODES:
            raise ValueError(f"Invalid dispatch mode '{mode}'; expected one of {sorted(VALID_DISPATCH_MODES)}")
        utc_dt = _normalize_utc(now_utc)
        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "🚨 Legal Draft Validation Gate Breach (Exit 1)",
                    "emoji": True,
                },
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Gate Failure Reason:*\n{reason}\n\n*Violations Detected:*\n"
                    + "\n".join(f"• {v}" for v in violations[:5]),
                },
            },
        ]
        return dispatch_slack_alert(
            title="Legal Draft Validation Gate FAILED (Exit 1)",
            blocks=blocks,
            severity="DANGER",
            now_utc=utc_dt,
            mode=mode,
            repo_root=self.repo_root,
        )

    @traced("idfc_dispute.sla_watchdog.notify_incoming_reply")
    def notify_incoming_reply(
        self,
        sender: str,
        subject: str,
        case_id: str,
        now_utc: datetime,
        mode: str = "dry_run",
    ) -> Dict[str, Any]:
        """Dispatches an alert when a bank reply or regulatory notice arrives."""
        if mode not in VALID_DISPATCH_MODES:
            raise ValueError(f"Invalid dispatch mode '{mode}'; expected one of {sorted(VALID_DISPATCH_MODES)}")
        utc_dt = _normalize_utc(now_utc)
        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "📬 Inbound Bank / RBI Communication Detected",
                    "emoji": True,
                },
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*From:* `{sender}`"},
                    {"type": "mrkdwn", "text": f"*Case/Ref:* `{case_id}`"},
                    {"type": "mrkdwn", "text": f"*Subject:* {subject}"},
                ],
            },
        ]
        return dispatch_slack_alert(
            title=f"Inbound Dispute Communication: {case_id}",
            blocks=blocks,
            severity="INFO",
            now_utc=utc_dt,
            mode=mode,
            repo_root=self.repo_root,
        )


if __name__ == "__main__":
    import sys

    now = datetime.now(timezone.utc)
    dog = SLAWatchdog()
    res = dog.audit_and_alert(now, mode="dry_run")
    slo_res = dog.evaluate_slo_budget(now_utc=now, mode="dry_run")
    res["slo_budget"] = slo_res
    print(json.dumps(res, indent=2))
    sys.exit(int(slo_res["exit_code"]))
