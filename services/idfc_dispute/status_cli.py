#!/usr/bin/env python3
"""Deterministic Complaint Status CLI Binary for IDFC Dispute Engine.

Reads local complaint, FSM, SLA, and lineage state hermetically (zero network/browser calls)
and returns binary POSIX exit codes:
  0: All complaints healthy / within SLA / resolved
  1: Any CRITICAL_BREACH, STATUTORY_WINDOW_EXPIRED, SLA_DEFAULT_TRIGGERED,
     missing/corrupt state, or evaluation error
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

try:
    from base.trace import traced
except ImportError:
    def traced(span_name: Optional[str] = None):
        def decorator(fn):
            return fn
        return decorator

from services.idfc_dispute.dispute_fsm import DisputeFSM
from services.idfc_dispute.dossier_schema import DisputeState
from services.idfc_dispute.sla_watchdog import (
    GENESIS_CLOSURE_DATE,
    SLAWatchdog,
    _normalize_utc,
    _parse_optional_iso,
)

BREACH_FLAGS = frozenset({
    "CRITICAL_BREACH",
    "STATUTORY_WINDOW_EXPIRED",
    "SLA_DEFAULT_TRIGGERED",
})


def _resolve_paths(
    repo_root: Optional[Path],
    state_file: Optional[Path],
    lineage_file: Optional[Path],
) -> Tuple[Path, Path, Path]:
    """Resolves state, lineage, and repo root paths deterministically."""
    base_dir = Path(__file__).resolve().parent
    default_root = base_dir.parent.parent
    effective_root = Path(repo_root) if repo_root is not None else default_root
    svc_dir = effective_root / "services" / "idfc_dispute"

    trunk_dir: Optional[Path] = None
    if repo_root is None and base_dir.parents[1].name.startswith("stream_"):
        trunk_dir = base_dir.parents[3] / "services" / "idfc_dispute"

    def _pick(explicit: Optional[Path], filename: str) -> Path:
        if explicit is not None:
            return Path(explicit)
        candidate = svc_dir / filename
        if not candidate.is_file() and trunk_dir is not None and (trunk_dir / filename).is_file():
            return trunk_dir / filename
        return candidate

    return (
        effective_root,
        _pick(state_file, "dispute_fsm_state.json"),
        _pick(lineage_file, "lineage_graph.json"),
    )


def _load_json_object(path: Path, missing_flag: str, corrupt_flag: str) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    """Loads a JSON object file without silent error swallowing."""
    if not path.is_file():
        return None, missing_flag, f"Missing required state file: {path}"
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        return None, corrupt_flag, f"Corrupt JSON in {path}: {exc}"
    if not isinstance(data, dict):
        return None, corrupt_flag, f"Expected JSON object in {path}, got {type(data).__name__}"
    return data, None, None


def _validate_lineage(lineage_data: Dict[str, Any], path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Validates lineage_graph.json structure and extracts summary fields."""
    root_sha = lineage_data.get("lineage_root_sha256")
    nodes = lineage_data.get("nodes")
    if not isinstance(root_sha, str) or not root_sha.strip():
        return None, f"Missing or invalid lineage_root_sha256 in {path}"
    if not isinstance(nodes, list):
        return None, f"Missing or invalid nodes list in {path}"
    nodes_count = lineage_data.get("nodes_count")
    if nodes_count is not None and nodes_count != len(nodes):
        return None, f"Lineage nodes_count mismatch in {path}: declared {nodes_count}, actual {len(nodes)}"

    edges = lineage_data.get("edges", [])
    if not isinstance(edges, list):
        return None, f"Invalid edges list in {path}"

    draft_targets = [
        n.get("node_id")
        for n in nodes
        if isinstance(n, dict) and n.get("node_type") == "DRAFT" and n.get("node_id")
    ]
    email_events_count = sum(
        1 for n in nodes if isinstance(n, dict) and n.get("node_type") == "EMAIL_EVENT"
    )
    return {
        "root_sha256": root_sha,
        "nodes_count": len(nodes),
        "edges_count": len(edges),
        "email_events_count": email_events_count,
        "draft_targets": draft_targets,
    }, None


def _extract_complaints(
    state_data: Dict[str, Any],
    fsm_state: str,
    resolved: bool,
    breach_flags: List[str],
) -> List[Dict[str, Any]]:
    """Extracts structured complaint records from FSM state schema."""
    complaints: List[Dict[str, Any]] = []
    overall_status = "RESOLVED" if resolved else ("BREACHED" if breach_flags else "HEALTHY")

    rbi_ref = state_data.get("rbi_complaint_ref")
    if rbi_ref:
        complaints.append({
            "complaint_id": str(rbi_ref),
            "channel": "RBI_CMS",
            "case_id": state_data.get("rbi_cms_case_id"),
            "fsm_state": fsm_state,
            "status": overall_status,
            "breach_flags": list(breach_flags),
        })

    bank_case = state_data.get("bank_latest_crm_case") or state_data.get("bank_crm_case")
    if bank_case:
        complaints.append({
            "complaint_id": str(bank_case),
            "channel": "BANK_CRM",
            "case_id": str(bank_case),
            "fsm_state": fsm_state,
            "status": overall_status,
            "breach_flags": list(breach_flags),
        })

    secondary_ref = state_data.get("rbi_secondary_complaint_ref")
    if secondary_ref:
        sec_status = str(state_data.get("rbi_secondary_complaint_status") or "UNKNOWN")
        sec_closed = sec_status.startswith("CLOSED_") or sec_status == "RESOLVED"
        complaints.append({
            "complaint_id": str(secondary_ref),
            "channel": "RBI_CMS_SECONDARY",
            "case_id": str(secondary_ref),
            "fsm_state": fsm_state,
            "status": sec_status if sec_closed else overall_status,
            "breach_flags": [] if sec_closed else list(breach_flags),
        })

    extra_complaints = state_data.get("complaints")
    if isinstance(extra_complaints, list):
        for item in extra_complaints:
            if not isinstance(item, dict):
                continue
            cid = item.get("complaint_id") or item.get("id")
            if not cid:
                continue
            item_state = str(item.get("fsm_state") or fsm_state)
            item_status = str(item.get("status") or overall_status)
            item_resolved = (
                item_state == DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN.value
                or item_status == "RESOLVED"
                or item_status.startswith("CLOSED_")
            )
            item_flags = [
                str(f) for f in item.get("breach_flags", []) if str(f) in BREACH_FLAGS
            ]
            if not item_resolved and item_status in BREACH_FLAGS and item_status not in item_flags:
                item_flags.append(item_status)
            complaints.append({
                "complaint_id": str(cid),
                "channel": str(item.get("channel") or "CUSTOM"),
                "case_id": str(item.get("case_id") or cid),
                "fsm_state": item_state,
                "status": item_status,
                "breach_flags": [] if item_resolved else item_flags,
            })

    return complaints


def _error_report(
    eval_iso: str,
    breach_flags: List[str],
    errors: List[str],
) -> Tuple[int, Dict[str, Any]]:
    return 1, {
        "status": "ERROR",
        "healthy": False,
        "exit_code": 1,
        "evaluation_time_utc": eval_iso,
        "fsm": {"current_state": "UNKNOWN", "rbi_parity_filed": False},
        "complaints": [],
        "sla": {},
        "breach_flags": breach_flags,
        "lineage": {},
        "errors": errors,
    }


@traced("idfc_dispute.status_cli.evaluate")
def evaluate_complaint_status(
    *,
    repo_root: Optional[Path] = None,
    state_file: Optional[Path] = None,
    lineage_file: Optional[Path] = None,
    now_utc: Optional[datetime | str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Evaluates complaint, FSM, SLA, and lineage status hermetically."""
    if now_utc is None:
        eval_dt = datetime.now(timezone.utc)
    elif isinstance(now_utc, str):
        parsed = _parse_optional_iso(now_utc)
        if parsed is None:
            return _error_report(
                now_utc,
                ["INVALID_TIMESTAMP"],
                [f"Invalid ISO-8601 --now timestamp: {now_utc}"],
            )
        eval_dt = parsed
    else:
        try:
            eval_dt = _normalize_utc(now_utc)
        except TypeError as exc:
            return _error_report("", ["INVALID_TIMESTAMP"], [str(exc)])

    eval_iso = eval_dt.isoformat()
    effective_root, state_path, lineage_path = _resolve_paths(
        repo_root, state_file, lineage_file
    )

    state_data, missing_or_corrupt, state_err = _load_json_object(
        state_path, "MISSING_STATE", "CORRUPT_STATE"
    )
    if state_data is None:
        return _error_report(eval_iso, [missing_or_corrupt or "CORRUPT_STATE"], [state_err or "Invalid state"])

    if "current_state" not in state_data:
        return _error_report(
            eval_iso,
            ["CORRUPT_STATE"],
            [f"Missing required key 'current_state' in {state_path}"],
        )

    try:
        fsm = DisputeFSM.from_json_file(str(state_path))
    except (ValueError, TypeError, OSError, json.JSONDecodeError) as exc:
        return _error_report(eval_iso, ["CORRUPT_STATE"], [f"FSM validation failed: {exc}"])

    lineage_data, lin_flag, lin_err = _load_json_object(
        lineage_path, "MISSING_LINEAGE", "CORRUPT_LINEAGE"
    )
    if lineage_data is None:
        return _error_report(eval_iso, [lin_flag or "CORRUPT_LINEAGE"], [lin_err or "Invalid lineage"])

    lineage_summary, lin_val_err = _validate_lineage(lineage_data, lineage_path)
    if lineage_summary is None:
        return _error_report(eval_iso, ["CORRUPT_LINEAGE"], [lin_val_err or "Corrupt lineage"])

    fsm_state_val = fsm.get_state().value
    is_resolved = fsm.get_state() == DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN

    if is_resolved:
        days_elapsed = max(0, (eval_dt.date() - GENESIS_CLOSURE_DATE).days)
        sla_summary = {
            "days_elapsed_since_closure": days_elapsed,
            "citizen_charter_status": "RESOLVED",
            "rb_ios_status": "RESOLVED",
            "bank_sla_status": "RESOLVED",
            "hold_status": "RESOLVED",
            "hold_active": False,
        }
        breach_flags: List[str] = []
        complaints = _extract_complaints(state_data, fsm_state_val, True, breach_flags)
        return 0, {
            "status": "RESOLVED",
            "healthy": True,
            "exit_code": 0,
            "evaluation_time_utc": eval_iso,
            "fsm": {
                "current_state": fsm_state_val,
                "rbi_parity_filed": fsm.rbi_parity_filed,
            },
            "complaints": complaints,
            "sla": sla_summary,
            "breach_flags": breach_flags,
            "lineage": lineage_summary,
            "errors": [],
        }

    try:
        watchdog = SLAWatchdog(repo_root=effective_root)
        watchdog.fsm_state = state_data
        metrics = watchdog.evaluate_sla(eval_dt)
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        return _error_report(eval_iso, ["SLA_EVALUATION_ERROR"], [f"SLA evaluation error: {exc}"])

    cc_status = metrics["citizen_charter"]["status"]
    rb_ios_status = metrics["rb_ios_clause_10"]["status"]
    bank_sla_status = metrics["bank_administrative_sla"]["status"]
    hold_status = metrics["bank_case_hold"]["status"]

    breach_flags = []
    for candidate in (cc_status, rb_ios_status, bank_sla_status):
        if candidate in BREACH_FLAGS and candidate not in breach_flags:
            breach_flags.append(candidate)

    complaints = _extract_complaints(state_data, fsm_state_val, False, breach_flags)
    for item in complaints:
        for flag in item.get("breach_flags", []):
            if flag in BREACH_FLAGS and flag not in breach_flags:
                breach_flags.append(flag)

    healthy = len(breach_flags) == 0
    exit_code = 0 if healthy else 1
    return exit_code, {
        "status": "HEALTHY" if healthy else "BREACHED",
        "healthy": healthy,
        "exit_code": exit_code,
        "evaluation_time_utc": eval_iso,
        "fsm": {
            "current_state": fsm_state_val,
            "rbi_parity_filed": fsm.rbi_parity_filed,
        },
        "complaints": complaints,
        "sla": {
            "days_elapsed_since_closure": metrics["days_elapsed_since_closure"],
            "citizen_charter_status": cc_status,
            "rb_ios_status": rb_ios_status,
            "bank_sla_status": bank_sla_status,
            "hold_status": hold_status,
            "hold_active": metrics["bank_case_hold"]["hold_active"],
            "escalation_tier": metrics["fight_schedule"]["escalation_tier"],
        },
        "breach_flags": breach_flags,
        "lineage": lineage_summary,
        "errors": [],
    }


def _format_summary(report: Dict[str, Any]) -> str:
    """Formats concise human-readable complaint status summary."""
    lines = [
        f"STATUS: {report['status']} (exit={report['exit_code']})",
        f"FSM_STATE: {report['fsm']['current_state']} (rbi_parity_filed={report['fsm']['rbi_parity_filed']})",
    ]
    sla = report.get("sla", {})
    if sla:
        lines.append(
            "SLA: "
            f"citizen_charter={sla.get('citizen_charter_status')} | "
            f"rb_ios={sla.get('rb_ios_status')} | "
            f"bank_72h={sla.get('bank_sla_status')} | "
            f"hold={sla.get('hold_status')}"
        )
    flags = report.get("breach_flags", [])
    lines.append(f"BREACH_FLAGS: {', '.join(flags) if flags else 'NONE'}")

    complaints = report.get("complaints", [])
    if complaints:
        lines.append("COMPLAINTS:")
        for c in complaints:
            lines.append(f"  - {c['complaint_id']} [{c['channel']}] status={c['status']}")

    lineage = report.get("lineage", {})
    if lineage.get("root_sha256"):
        lines.append(
            f"LINEAGE: sha256={lineage['root_sha256'][:16]}... "
            f"nodes={lineage.get('nodes_count', 0)} edges={lineage.get('edges_count', 0)}"
        )

    for err in report.get("errors", []):
        lines.append(f"ERROR: {err}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic IDFC Dispute Complaint Status CLI"
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit deterministic JSON status output",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Optional repository root containing services/idfc_dispute/",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="Optional explicit path to dispute_fsm_state.json",
    )
    parser.add_argument(
        "--lineage-file",
        type=Path,
        default=None,
        help="Optional explicit path to lineage_graph.json",
    )
    parser.add_argument(
        "--now",
        type=str,
        default=None,
        help="Optional deterministic ISO-8601 timestamp for evaluation",
    )
    args = parser.parse_args(argv)

    exit_code, report = evaluate_complaint_status(
        repo_root=args.repo_root,
        state_file=args.state_file,
        lineage_file=args.lineage_file,
        now_utc=args.now,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_format_summary(report))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
