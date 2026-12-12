"""services.idfc_dispute.forensic_gate: Deterministic Binary Gate CLI.

Enforces strict POSIX binary exit codes across:
  Valve 1: Evidence Manifest & Ledger SHA-256 Hash Chain Integrity + PDF Disk Verification.
  Valve 2: Exact Mathematical Identity (5228600 - 2611800 == 2616800, utilized == 0, net_payable == 0).
  Valve 3: Anti-Drift Grace Date Audit (Rejects 02-Dec-2026 premature extension; enforces quarantine on AFQxRzaAAA=).
  Valve 4: Litigation Provenance Anchor Verification in Compiled Drafts.

Exit Codes:
  Exit 0: PASS - All 4 forensic valves verified green.
  Exit 1: FAIL / DRIFT / EVIDENCE MISSING - Triggers hard block + Slack alert.
  Exit 2: FAIL-CLOSED - Missing or corrupt JSON manifest / CLI arg error.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

from base.trace import traced
from services.idfc_dispute.slack_alerter import dispatch_slack_alert
from services.idfc_dispute.slo_budget import IDFCDisputeSLOBudgetEnforcer


@dataclass
class ForensicValveResult:
    valve_name: str
    exit_code: int  # 0: PASS, 1: FAIL, 2: ERROR
    status: str  # "PASSED" | "FAILED" | "ERROR"
    details: str
    violations: List[str] = field(default_factory=list)


@dataclass
class ForensicGateReport:
    decision: str  # "ALLOW" | "DENY" | "FAIL_CLOSED"
    exit_code: int
    valves: List[ForensicValveResult]
    violations: List[str]
    checked_at_iso: str
    slo_report: Optional[Dict[str, Any]] = None


def _verify_hash_chain(records: List[Dict[str, Any]]) -> Tuple[bool, List[str]]:
    violations: List[str] = []
    prev_h = '0' * 64
    for idx, rec in enumerate(records):
        entry_h = rec.get('entry_hash')
        stored_prev = rec.get('prev_hash')
        if stored_prev != prev_h:
            violations.append(f'Record {rec.get("record_id", idx)} prev_hash break: expected {prev_h[:12]} got {str(stored_prev)[:12]}')
        clean = {k: v for k, v in rec.items() if k != 'entry_hash'}
        payload = json.dumps(clean, sort_keys=True)
        computed_h = hashlib.sha256(payload.encode('utf-8')).hexdigest()
        if computed_h != entry_h:
            violations.append(f'Record {rec.get("record_id", idx)} entry_hash mismatch: expected {computed_h[:12]} got {str(entry_h)[:12]}')
        prev_h = entry_h or computed_h
    return len(violations) == 0, violations


@traced("idfc_dispute.forensic_gate.evaluate")
def evaluate_forensic_gate(
    repo_root: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
    manifest_path: Optional[Path] = None,
    ledger_path: Optional[Path] = None,
    facts_path: Optional[Path] = None,
    slo_enforcer: Optional[IDFCDisputeSLOBudgetEnforcer] = None,
    slo_path: Optional[Path] = None,
    slack_alert: bool = False,
    slack_mode: str = "dry_run",
    slack_channel: Optional[str] = None,
    slack_client: Optional[Any] = None,
    http_post: Optional[Any] = None,
) -> ForensicGateReport:
    if repo_root is None:
        repo_root = Path(__file__).resolve().parent.parent.parent
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    svc_dir = repo_root / 'services' / 'idfc_dispute'
    base_dir = Path(__file__).resolve().parent
    trunk_dir = base_dir.parents[3] / 'services' / 'idfc_dispute' if base_dir.parents[1].name.startswith('stream_') else None

    def _resolve_ro(name: str) -> Path:
        p = svc_dir / name
        if not p.is_file() and trunk_dir is not None and (trunk_dir / name).is_file():
            return trunk_dir / name
        return p

    m_path = manifest_path or _resolve_ro('evidence_manifest.json')
    l_path = ledger_path or _resolve_ro('chronology_ledger.jsonl')
    f_path = facts_path or _resolve_ro('case_facts.json')
    g_path = _resolve_ro('gotchas.json')
    s_path = _resolve_ro('fight_schedule.json')

    try:
        if slo_enforcer is not None:
            active_slo = slo_enforcer
        elif slo_path is not None:
            active_slo = IDFCDisputeSLOBudgetEnforcer(slo_path=slo_path)
        else:
            resolved_slo = _resolve_ro('slo.json')
            active_slo = IDFCDisputeSLOBudgetEnforcer(
                slo_path=resolved_slo if resolved_slo.is_file() else None
            )
    except Exception as exc:
        slo_err = f'SLO Spec load failure: {exc}'
        v_slo = ForensicValveResult(
            valve_name='Valve 0: SLO Budget Specification',
            exit_code=1,
            status='FAILED',
            details=slo_err,
            violations=[slo_err],
        )
        if slack_alert:
            dispatch_slack_alert(
                title='IDFC Dispute Forensic Gate SLO Spec Breach (Exit 1)',
                blocks=[{
                    'type': 'section',
                    'text': {'type': 'mrkdwn', 'text': f'*SLO Spec Error:*\n• {slo_err}'},
                }],
                severity='DANGER',
                now_utc=now_utc,
                mode=slack_mode,
                repo_root=repo_root,
                channel=slack_channel,
                slack_client=slack_client,
                http_post=http_post,
            )
        return ForensicGateReport(
            decision='DENY',
            exit_code=1,
            valves=[v_slo],
            violations=[slo_err],
            checked_at_iso=now_utc.isoformat(),
            slo_report=None,
        )

    valves: List[ForensicValveResult] = []
    all_violations: List[str] = []

    # Valve 0: File Existence & Schema (Exit 2 if missing)
    if not m_path.is_file() or not l_path.is_file() or not f_path.is_file() or not g_path.is_file() or not s_path.is_file():
        missing = [str(p) for p in [m_path, l_path, f_path, g_path, s_path] if not p.is_file()]
        v0 = ForensicValveResult(
            valve_name='Valve 0: Manifest File Existence',
            exit_code=2,
            status='ERROR',
            details=f'Missing critical manifest files: {missing}',
            violations=[f'Missing file: {m}' for m in missing]
        )
        return ForensicGateReport(
            decision='FAIL_CLOSED',
            exit_code=2,
            valves=[v0],
            violations=v0.violations,
            checked_at_iso=now_utc.isoformat(),
        )

    try:
        with open(m_path, 'r', encoding='utf-8') as f:
            manifest = json.load(f)
        with open(f_path, 'r', encoding='utf-8') as f:
            facts = json.load(f)
        ledger_lines: List[Dict[str, Any]] = []
        with open(l_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line:
                    ledger_lines.append(json.loads(line))
    except Exception as e:
        v_err = ForensicValveResult(
            valve_name='Valve 0: JSON Deserialization',
            exit_code=2,
            status='ERROR',
            details=f'JSON parse error: {e}',
            violations=[str(e)]
        )
        return ForensicGateReport(
            decision='FAIL_CLOSED',
            exit_code=2,
            valves=[v_err],
            violations=[str(e)],
            checked_at_iso=now_utc.isoformat(),
        )

    # -------------------------------------------------------------------------
    # Valve 1: Hash Chain Integrity & PDF Disk Verification
    # -------------------------------------------------------------------------
    v1_violations: List[str] = []
    ok_m, errs_m = _verify_hash_chain(manifest.get('email_records', []))
    if not ok_m:
        v1_violations.extend([f'evidence_manifest: {e}' for e in errs_m])

    # Check chronology ledger hash chain
    prev_h = '0' * 64
    for idx, row in enumerate(ledger_lines):
        r_prev = row.get('prev_hash')
        r_entry = row.get('entry_hash')
        if r_prev != prev_h:
            v1_violations.append(f'chronology_ledger row {idx} prev_hash break: expected {prev_h[:12]} got {str(r_prev)[:12]}')
        clean = dict(row)
        clean.pop('entry_hash', None)
        clean.pop('prev_hash', None)
        canonical = json.dumps(clean, sort_keys=True)
        c_h = hashlib.sha256(f"{prev_h}:{canonical}".encode('utf-8')).hexdigest()
        if c_h != r_entry:
            v1_violations.append(f'chronology_ledger row {idx} entry_hash mismatch: expected {c_h[:12]} got {str(r_entry)[:12]}')
        prev_h = r_entry or c_h

    # Check PDF exhibits on disk
    dossier_base = Path.home() / 'Projects/IDFC_FIRST_Bank_Dispute_Dossier'
    for ex in manifest.get('pdf_exhibits', []):
        rel = ex.get('relative_path')
        exp_sha = ex.get('sha256')
        exp_size = ex.get('byte_size')
        canon = ex.get('canonical_filename')
        if not rel or not exp_sha:
            v1_violations.append(f'Exhibit {canon} missing relative_path or sha256 in manifest')
            continue
        full_p = dossier_base / rel
        if not full_p.is_file():
            # Check fallback in services or workspace
            fallback = svc_dir / canon
            if fallback.is_file():
                full_p = fallback
            else:
                v1_violations.append(f'PDF Exhibit missing on disk: {canon} ({rel})')
                continue
        with open(full_p, 'rb') as fp:
            data = fp.read()
            actual_sha = hashlib.sha256(data).hexdigest()
            if actual_sha != exp_sha:
                v1_violations.append(f'PDF Exhibit SHA-256 tampered: {canon} expected {exp_sha} got {actual_sha}')

    v1_code = 0 if not v1_violations else 1
    valves.append(ForensicValveResult(
        valve_name='Valve 1: Manifest Hash Chain & PDF Disk Integrity',
        exit_code=v1_code,
        status='PASSED' if v1_code == 0 else 'FAILED',
        details=f'Verified {len(manifest.get("email_records", []))} email records and {len(manifest.get("pdf_exhibits", []))} PDF exhibits.',
        violations=v1_violations
    ))
    all_violations.extend(v1_violations)

    # -------------------------------------------------------------------------
    # Valve 2: Mathematical Identity
    # -------------------------------------------------------------------------
    v2_violations: List[str] = []
    paise = manifest.get('paise_accounting', {})
    gross = paise.get('gross_disputed_paise', 0)
    conceded = paise.get('conceded_relief_paise', 0)
    residual = paise.get('residual_demand_paise', 0)
    utilized = paise.get('utilized_paise', -1)
    net_payable = paise.get('net_payable_paise', -1)

    if gross - conceded != residual:
        v2_violations.append(f'Paise identity breached: gross ({gross}) - conceded ({conceded}) != residual ({residual})')
    if residual != 2616800:
        v2_violations.append(f'Residual demand must be exactly 2616800 paise (₹26,168.00); found {residual}')
    if gross != 5228600:
        v2_violations.append(f'Gross disputed demand must be 5228600 paise (₹52,286.00); found {gross}')
    if conceded != 2611800:
        v2_violations.append(f'Conceded relief must be 2611800 paise (₹26,118.00); found {conceded}')
    if utilized != 0:
        v2_violations.append(f'Commercial utilization invariant breached: utilized_paise must be 0; found {utilized}')
    if net_payable != 0:
        v2_violations.append(f'Non-negotiable relief breached: net_payable_paise must be 0; found {net_payable}')

    # Check case_facts matches
    f_res = facts.get('residual_demand_paise', 0)
    if f_res != residual:
        v2_violations.append(f'case_facts.json residual_demand_paise ({f_res}) mismatch with manifest ({residual})')

    v2_code = 0 if not v2_violations else 1
    valves.append(ForensicValveResult(
        valve_name='Valve 2: Mathematical Identity & Net Zero Target',
        exit_code=v2_code,
        status='PASSED' if v2_code == 0 else 'FAILED',
        details=f'Identity confirmed: ₹52,286.00 - ₹26,118.00 == ₹26,168.00 | Net Payable: ₹0.00',
        violations=v2_violations
    ))
    all_violations.extend(v2_violations)

    # -------------------------------------------------------------------------
    # Valve 3: Anti-Drift Grace Date Audit
    # -------------------------------------------------------------------------
    v3_violations: List[str] = []
    # Reject 02-Dec-2026 being treated as agreed grace period
    for rec in manifest.get('email_records', []):
        fact = rec.get('key_legal_fact', '')
        action = rec.get('subject', '')
        if '02-Dec' in fact or '02-Dec' in action:
            v3_violations.append(f'Record {rec.get("record_id")} contains premature grace date 02-Dec')
        if rec.get('m365_message_id') == 'AAMkAGVmZDBkYmY1LWM5M2QtNDZlNi1iNDFiLWVmZjI4M2YzY2ViNwBGAAAAAAA1TZtTqNXFTZxUFzQgujhtBwAvIjNOVMfMSb_zCuvgPSFMAAAAAAEPAAAvIjNOVMfMSb_zCuvgPSFMAAFQxRzaAAA=':
            if rec.get('direction') != 'QUARANTINED_DRAFT':
                v3_violations.append('M365 Draft AFQxRzaAAA= must be strictly quarantined as QUARANTINED_DRAFT')

    v3_code = 0 if not v3_violations else 1
    valves.append(ForensicValveResult(
        valve_name='Valve 3: Anti-Drift Grace Date & Draft Quarantine',
        exit_code=v3_code,
        status='PASSED' if v3_code == 0 else 'FAILED',
        details='Zero 02-Dec premature extensions; unsent draft quarantined.',
        violations=v3_violations
    ))
    all_violations.extend(v3_violations)

    # -------------------------------------------------------------------------
    # Valve 4: Litigation Provenance Anchor & Lineage Verification
    # -------------------------------------------------------------------------
    v4_violations: List[str] = []
    from services.idfc_dispute.lineage_graph import LineageGraphEngine
    from services.idfc_dispute.legal_draft_compiler import LegalDraftCompiler
    try:
        lineage_engine = LineageGraphEngine(repo_root=repo_root)
        lineage_res = lineage_engine.verify_lineage()
        if not lineage_res.is_valid:
            v4_violations.extend([f'Lineage Graph: {v}' for v in lineage_res.violations])

        # Blind Spot #5: Runtime outbox sweep for untracked / unsealed drafts
        outbox_dir = svc_dir / 'outbox'
        if outbox_dir.is_dir():
            expected_lineage_tag = f"[LINEAGE_ROOT:{lineage_res.lineage_root_sha256}]"
            for out_file in outbox_dir.glob("*.txt"):
                txt = out_file.read_text(encoding="utf-8")
                if expected_lineage_tag not in txt:
                    v4_violations.append(
                        f"Outbox sweep breach: {out_file.name} lacks valid {expected_lineage_tag} header"
                    )

        compiler = LegalDraftCompiler(repo_root=repo_root)
        nodal_draft = compiler.compile_nodal_rejoinder(now_utc=now_utc)
        code_n, viols_n = compiler.validate_draft(nodal_draft, now_utc=now_utc)
        if code_n != 0:
            v4_violations.extend([f'Nodal Draft: {v}' for v in viols_n])
        rbi_draft = compiler.compile_rbi_ombudsman_petition(now_utc=now_utc)
        code_r, viols_r = compiler.validate_draft(rbi_draft, now_utc=now_utc)
        if code_r != 0:
            v4_violations.extend([f'RBI Draft: {v}' for v in viols_r])
    except Exception as e:
        v4_violations.append(f'Draft compilation exception: {e}')

    v4_code = 0 if not v4_violations else 1
    valves.append(ForensicValveResult(
        valve_name='Valve 4: Litigation Provenance Anchor Verification',
        exit_code=v4_code,
        status='PASSED' if v4_code == 0 else 'FAILED',
        details='All sentences verified with [FACT:...], [EVENT:...], [RBI:...], [LINEAGE_ROOT:...] provenance anchors.',
        violations=v4_violations
    ))
    all_violations.extend(v4_violations)

    ledger_lineage_ok = (v1_code == 0) and not any(
        v.startswith('Lineage Graph:') or v.startswith('Outbox sweep breach:')
        for v in v4_violations
    )
    active_slo.record_ledger_lineage_integrity(ledger_lineage_ok)
    active_slo.record_mathematical_identity(v2_code == 0)
    active_slo.record_forensic_gate_pass(all(v.exit_code == 0 for v in valves))

    slo_report = active_slo.evaluate()
    if not slo_report.compliant:
        all_violations.append(
            f"SLO Budget Breach (Exit 1): {', '.join(slo_report.breached_slos)}"
        )

    overall_code = 0 if (all(v.exit_code == 0 for v in valves) and slo_report.compliant) else 1
    if overall_code != 0 and slack_alert:
        dispatch_slack_alert(
            title='Forensic Gate FAILED (Exit 1)',
            blocks=[
                {
                    'type': 'section',
                    'text': {
                        'type': 'mrkdwn',
                        'text': '*Forensic Gate Violations Detected:*\n'
                        + '\n'.join(f'• {v}' for v in all_violations[:5]),
                    },
                }
            ],
            severity='DANGER',
            now_utc=now_utc,
            mode=slack_mode,
            repo_root=repo_root,
            channel=slack_channel,
            slack_client=slack_client,
            http_post=http_post,
        )

    return ForensicGateReport(
        decision='ALLOW' if overall_code == 0 else 'DENY',
        exit_code=overall_code,
        valves=valves,
        violations=all_violations,
        checked_at_iso=now_utc.isoformat(),
        slo_report=slo_report.model_dump(mode='json'),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description='Deterministic Forensic Gate CLI')
    parser.add_argument('--check-all', action='store_true', help='Execute all 4 forensic valves')
    parser.add_argument('--now', type=str, default=None, help='Explicit ISO8601 UTC timestamp')
    parser.add_argument('--manifest', type=str, default=None, help='Explicit evidence_manifest.json path')
    parser.add_argument('--facts', type=str, default=None, help='Explicit case_facts.json path')
    parser.add_argument('--ledger', type=str, default=None, help='Explicit chronology_ledger.jsonl path')
    parser.add_argument('--slo-path', type=str, default=None, help='Explicit slo.json path')
    parser.add_argument('--slack-alert', action='store_true', help='Dispatch Slack alert on failure')
    parser.add_argument(
        '--slack-mode',
        choices=['dry_run', 'live', 'submit'],
        default='dry_run' if os.getenv('PYTEST_CURRENT_TEST') else 'live',
        help='Slack dispatch mode on failure',
    )
    args = parser.parse_args()

    now_utc = datetime.now(timezone.utc)
    if args.now:
        try:
            now_utc = datetime.fromisoformat(args.now)
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
        except ValueError as e:
            print(f'Invalid --now timestamp: {e}', file=sys.stderr)
            sys.exit(2)

    m_path = Path(args.manifest) if args.manifest else None
    f_path = Path(args.facts) if args.facts else None
    l_path = Path(args.ledger) if args.ledger else None
    s_path = Path(args.slo_path) if args.slo_path else None

    report = evaluate_forensic_gate(
        now_utc=now_utc,
        manifest_path=m_path,
        facts_path=f_path,
        ledger_path=l_path,
        slo_path=s_path,
        slack_alert=args.slack_alert,
        slack_mode=args.slack_mode,
    )

    print(json.dumps(asdict(report), indent=2))
    sys.exit(report.exit_code)


if __name__ == '__main__':
    main()
