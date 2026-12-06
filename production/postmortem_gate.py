#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Blameless Postmortem & Binary-Authorization Attestation Gate.

Enforces Google SRE postmortem culture and Binary Authorization invariants:
blocks production deployments if overdue P0/P1 reliability action items exist
and cryptographically verifies HMAC-SHA256 ledger attestations to prevent tampering.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple


def parse_utc_timestamp(ts: str) -> datetime:
    """Parses ISO-8601 UTC timestamp string into timezone-aware datetime."""
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"Invalid timestamp string: {ts!r}")
    normalized = ts.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class ActionItem:
    """Reliability postmortem action item."""

    action_id: str
    severity: str  # "P0", "P1", "P2", "P3"
    title: str
    status: str    # "VERIFIED_CLOSED", "OPEN", "IN_PROGRESS", "WONT_FIX"
    due_date_utc: datetime
    owner: str = "sre-reliability@google.com"

    def is_overdue(self, now_utc: datetime) -> bool:
        """Returns True if P0/P1 action item is not closed and past due."""
        if self.severity.upper() in ("P0", "P1"):
            if self.status.upper() != "VERIFIED_CLOSED":
                return self.due_date_utc < now_utc
        return False


@dataclass(frozen=True)
class IncidentPostmortem:
    """Incident postmortem record."""

    incident_id: str
    service: str
    severity: str  # "SEV-0", "SEV-1", "SEV-2"
    summary: str
    action_items: List[ActionItem] = field(default_factory=list)


@dataclass(frozen=True)
class PostmortemGateReport:
    """Evaluation result for the postmortem and attestation release gate."""

    service: str
    attestation_verified: bool
    signer: Optional[str]
    total_action_items: int
    overdue_p0_p1_count: int
    open_action_items_count: int
    closed_action_items_count: int
    decision: str  # "RELEASE_PERMITTED" or "RELEASE_BLOCKED_OVERDUE_ACTION_ITEMS" or "RELEASE_BLOCKED_INVALID_ATTESTATION"
    passed: bool
    exit_code: int
    overdue_items: List[Dict[str, Any]] = field(default_factory=list)
    details: List[str] = field(default_factory=list)


def compute_canonical_ledger_bytes(ledger_dict: Dict[str, Any]) -> bytes:
    """Extracts all non-signature fields and serializes canonically for HMAC signing."""
    filtered = {k: v for k, v in ledger_dict.items() if k != "attestation_sig"}
    return json.dumps(filtered, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_ledger(
    ledger_dict: Dict[str, Any],
    secret_key: str,
    signer: str = "sre-authority@google.com",
) -> Dict[str, Any]:
    """Generates a cryptographic HMAC-SHA256 signature and returns the signed ledger."""
    if not secret_key:
        raise ValueError("secret_key cannot be empty")
    data_copy = dict(ledger_dict)
    data_copy["attestation_signer"] = signer
    if "timestamp_utc" not in data_copy:
        data_copy["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
    canonical_bytes = compute_canonical_ledger_bytes(data_copy)
    sig = hmac.new(
        secret_key.encode("utf-8"), canonical_bytes, hashlib.sha256
    ).hexdigest()
    data_copy["attestation_sig"] = sig
    return data_copy


def verify_ledger_signature(
    ledger_dict: Dict[str, Any], secret_key: str
) -> Tuple[bool, Optional[str]]:
    """Verifies HMAC-SHA256 attestation signature over canonical ledger payload."""
    provided_sig = ledger_dict.get("attestation_sig")
    if not provided_sig or not isinstance(provided_sig, str):
        return False, "Missing 'attestation_sig' in ledger"
    if not secret_key:
        return False, "Secret key is empty"

    canonical_bytes = compute_canonical_ledger_bytes(ledger_dict)
    computed_sig = hmac.new(
        secret_key.encode("utf-8"), canonical_bytes, hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(provided_sig, computed_sig):
        return False, "Cryptographic attestation signature mismatch (tampering detected)"

    signer = ledger_dict.get("attestation_signer", "unknown@google.com")
    return True, signer


def parse_action_item(item: Dict[str, Any]) -> ActionItem:
    """Parses and validates a single action item dict."""
    aid = item.get("action_id") or item.get("id")
    sev = item.get("severity", "P2").upper()
    title = item.get("title", "Untitled action item")
    status = item.get("status", "OPEN").upper()
    due_str = item.get("due_date_utc") or item.get("due_date")
    owner = item.get("owner", "sre-reliability@google.com")

    if not aid or not due_str:
        raise ValueError(f"Action item missing required fields (action_id, due_date_utc): {item}")

    due_dt = parse_utc_timestamp(due_str)
    return ActionItem(
        action_id=aid,
        severity=sev,
        title=title,
        status=status,
        due_date_utc=due_dt,
        owner=owner,
    )


def evaluate_postmortem_gate(
    service: str,
    ledger_dict: Dict[str, Any],
    secret_key: str,
    now_utc: datetime,
) -> PostmortemGateReport:
    """Evaluates service reliability ledger against cryptographic and action item SLA invariants."""
    details: List[str] = []

    # 1. Cryptographic Attestation Signature Verification
    sig_valid, sig_msg = verify_ledger_signature(ledger_dict, secret_key)
    if not sig_valid:
        details.append(f"Attestation failure: {sig_msg}")
        return PostmortemGateReport(
            service=service,
            attestation_verified=False,
            signer=None,
            total_action_items=0,
            overdue_p0_p1_count=0,
            open_action_items_count=0,
            closed_action_items_count=0,
            decision="RELEASE_BLOCKED_INVALID_ATTESTATION",
            passed=False,
            exit_code=1,
            details=details,
        )

    signer = sig_msg
    details.append(f"Cryptographic attestation signature verified (Signer: {signer})")

    # 2. Parse incidents and evaluate action items
    incidents_raw = ledger_dict.get("incidents", [])
    if not isinstance(incidents_raw, list):
        raise ValueError("'incidents' must be a list of incident objects")

    total_items = 0
    overdue_p0_p1_items: List[Dict[str, Any]] = []
    open_count = 0
    closed_count = 0

    for inc in incidents_raw:
        if not isinstance(inc, dict):
            continue
        inc_service = inc.get("service", service)
        # Filter action items relevant to this service or global
        if inc_service != service and inc_service != "global":
            continue

        raw_items = inc.get("action_items", [])
        for raw_item in raw_items:
            total_items += 1
            ai = parse_action_item(raw_item)
            if ai.status == "VERIFIED_CLOSED":
                closed_count += 1
            else:
                open_count += 1
                if ai.is_overdue(now_utc):
                    overdue_p0_p1_items.append({
                        "action_id": ai.action_id,
                        "incident_id": inc.get("incident_id", "UNKNOWN"),
                        "severity": ai.severity,
                        "title": ai.title,
                        "status": ai.status,
                        "due_date_utc": ai.due_date_utc.isoformat(),
                        "owner": ai.owner,
                    })
                    details.append(
                        f"Overdue reliability action item: [{ai.severity}] {ai.action_id} '{ai.title}' "
                        f"(Status: {ai.status}, Due: {ai.due_date_utc.isoformat()} < Now: {now_utc.isoformat()})"
                    )

    # Top-level action_items support (direct action items outside incident wrapper)
    top_items = ledger_dict.get("action_items", [])
    if isinstance(top_items, list):
        for raw_item in top_items:
            total_items += 1
            ai = parse_action_item(raw_item)
            if ai.status == "VERIFIED_CLOSED":
                closed_count += 1
            else:
                open_count += 1
                if ai.is_overdue(now_utc):
                    overdue_p0_p1_items.append({
                        "action_id": ai.action_id,
                        "incident_id": "SERVICE_LEDGER",
                        "severity": ai.severity,
                        "title": ai.title,
                        "status": ai.status,
                        "due_date_utc": ai.due_date_utc.isoformat(),
                        "owner": ai.owner,
                    })
                    details.append(
                        f"Overdue reliability action item: [{ai.severity}] {ai.action_id} '{ai.title}' "
                        f"(Status: {ai.status}, Due: {ai.due_date_utc.isoformat()} < Now: {now_utc.isoformat()})"
                    )

    # Gate decision
    if overdue_p0_p1_items:
        decision = "RELEASE_BLOCKED_OVERDUE_ACTION_ITEMS"
        passed = False
        exit_code = 1
    else:
        decision = "RELEASE_PERMITTED"
        passed = True
        exit_code = 0
        details.append(
            f"Zero overdue P0/P1 action items for service '{service}'. (Total evaluated: {total_items}, Closed: {closed_count})"
        )

    return PostmortemGateReport(
        service=service,
        attestation_verified=True,
        signer=signer,
        total_action_items=total_items,
        overdue_p0_p1_count=len(overdue_p0_p1_items),
        open_action_items_count=open_count,
        closed_action_items_count=closed_count,
        decision=decision,
        passed=passed,
        exit_code=exit_code,
        overdue_items=overdue_p0_p1_items,
        details=details,
    )


def load_ledger_json(raw: str) -> Dict[str, Any]:
    """Loads and validates ledger payload."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Corrupt JSON ledger: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Ledger payload must be a JSON object, got {type(data).__name__}")
    return data


def main(argv: Optional[List[str]] = None) -> int:
    """CLI contract runner for Blameless Postmortem & Binary Authorization Gate:

    Exit 0: Zero overdue P0/P1 action items + valid HMAC signature.
    Exit 1: Overdue action items OR invalid/tampered signature.
    Exit 2: Missing env var, corrupt ledger, missing arguments / schema error.
    """
    parser = argparse.ArgumentParser(
        description="Blameless Postmortem & Binary-Authorization Attestation Gate."
    )
    parser.add_argument(
        "--service",
        required=True,
        help="Target service name to evaluate (e.g. vqlake, botmart, idfc_dispute)",
    )
    parser.add_argument(
        "--ledger",
        required=True,
        help="Path to postmortem ledger JSON file or inline JSON string",
    )
    parser.add_argument(
        "--now",
        required=True,
        help="Explicit UTC timestamp ISO-8601 string (e.g. 2026-11-27T12:00:00Z)",
    )
    parser.add_argument(
        "--secret-env",
        required=True,
        help="Environment variable name holding the HMAC-SHA256 attestation secret key",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output structured JSON verdict",
    )

    if argv is None:
        argv = sys.argv[1:]

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2

    # Check secret-env
    secret_key = os.environ.get(args.secret_env)
    if not secret_key:
        sys.stderr.write(
            f"Error: Environment variable '{args.secret_env}' is not set or empty.\n"
        )
        return 2

    # Parse --now
    try:
        now_utc = parse_utc_timestamp(args.now)
    except ValueError as exc:
        sys.stderr.write(f"Error: Invalid --now timestamp: {exc}\n")
        return 2

    # Load ledger
    try:
        l_str = args.ledger.strip()
        if l_str.startswith("{"):
            raw_ledger = l_str
        else:
            raw_ledger = Path(args.ledger).read_text(encoding="utf-8")
        ledger = load_ledger_json(raw_ledger)
    except Exception as exc:
        sys.stderr.write(f"Error loading --ledger: {exc}\n")
        return 2

    try:
        report = evaluate_postmortem_gate(
            service=args.service,
            ledger_dict=ledger,
            secret_key=secret_key,
            now_utc=now_utc,
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    out_dict = {
        "service": report.service,
        "decision": report.decision,
        "passed": report.passed,
        "exit_code": report.exit_code,
        "attestation_verified": report.attestation_verified,
        "signer": report.signer,
        "total_action_items": report.total_action_items,
        "overdue_p0_p1_count": report.overdue_p0_p1_count,
        "open_action_items_count": report.open_action_items_count,
        "closed_action_items_count": report.closed_action_items_count,
        "overdue_items": report.overdue_items,
        "details": report.details,
    }

    if args.json:
        print(json.dumps(out_dict, indent=2))
    else:
        symbol = "🟢 RELEASE PERMITTED" if report.passed else "❌ RELEASE BLOCKED"
        print(f"[POSTMORTEM-GATE] {symbol} · Exit Code: {report.exit_code}")
        print(
            f"  • Service: {report.service} | Attestation: {'VERIFIED' if report.attestation_verified else 'FAILED'} | "
            f"Overdue P0/P1: {report.overdue_p0_p1_count} (Open: {report.open_action_items_count}, Total: {report.total_action_items})"
        )
        print(f"  • Decision: {report.decision}")
        if report.details:
            print("  • Diagnostic Details:")
            for d in report.details:
                print(f"     - {d}")

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
