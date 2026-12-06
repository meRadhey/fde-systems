#!/usr/bin/env python3
"""
services/idfc_dispute/dispatch_parser.py: Deterministic Regex Ingestion Engine for Inbound Bank & RBI Dispatches.
Extracts:
  - Bank CRM Cases (\d{10})
  - RBI Complaint References (N202627\d{8,9} / RB-IOS-N202627\d{8,9})
  - RBI CMS Case IDs (\d{10})
  - Regulatory Clauses (Clause 10(1)(i), 14(8)(e), 15)
Updates dispute_fsm_state.json via atomic compare-and-swap.
"""

from __future__ import annotations
import sys
import os
import re
import json
from pathlib import Path
from datetime import datetime, timezone

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_base_dir = Path(__file__).resolve().parent
FSM_FILE = _base_dir / "dispute_fsm_state.json"
if not FSM_FILE.is_file() and _base_dir.parents[1].name.startswith("stream_"):
    _trunk_fsm = _base_dir.parents[3] / "services" / "idfc_dispute" / "dispute_fsm_state.json"
    if _trunk_fsm.is_file():
        FSM_FILE = _trunk_fsm

BANK_CASE_PATTERN = re.compile(r"(?:Case\s*(?:#|ID|Ref)?\s*[:\-]?\s*)(\d{10})", re.IGNORECASE)
RBI_COMPLAINT_PATTERN = re.compile(r"\b(N202627\d{8,9}|RB-IOS-N202627\d{8,9})\b", re.IGNORECASE)
RBI_CMS_CASE_PATTERN = re.compile(r"(?:Case\s*ID\s*:\s*|CMS\s*Case\s*:\s*)(\d{10})", re.IGNORECASE)
CLAUSE_PATTERN = re.compile(r"(Clause\s*(?:10\(1\)\(i\)|14\(8\)\(e\)|15))", re.IGNORECASE)


def parse_text_content(content: str) -> dict:
    bank_cases = list(dict.fromkeys(BANK_CASE_PATTERN.findall(content)))
    rbi_complaints = list(dict.fromkeys(RBI_COMPLAINT_PATTERN.findall(content)))
    cms_cases = list(dict.fromkeys(RBI_CMS_CASE_PATTERN.findall(content)))
    clauses = list(dict.fromkeys(CLAUSE_PATTERN.findall(content)))

    return {
        "bank_cases": bank_cases,
        "rbi_complaints": rbi_complaints,
        "cms_cases": cms_cases,
        "clauses": clauses,
    }


def update_fsm_atomic(extracted: dict, source_file: str) -> bool:
    if not FSM_FILE.exists():
        print(f"❌ FSM file missing: {FSM_FILE}", file=sys.stderr)
        return False

    with open(FSM_FILE, "r", encoding="utf-8") as f:
        fsm = json.load(f)

    changed = False

    if extracted["bank_cases"]:
        existing_cases = fsm.get("bank_executive_crm_cases", [])
        for c in extracted["bank_cases"]:
            if c not in existing_cases:
                existing_cases.append(c)
                changed = True
        fsm["bank_executive_crm_cases"] = existing_cases
        latest_c = extracted["bank_cases"][-1]
        if fsm.get("bank_latest_crm_case") != latest_c:
            fsm["bank_latest_crm_case"] = latest_c
            fsm["bank_latest_crm_ack_at"] = datetime.now(timezone.utc).isoformat()
            changed = True

    for r in extracted["rbi_complaints"]:
        clean_r = r.upper()
        if "N202627014022399" not in clean_r:
            if fsm.get("rbi_secondary_complaint_ref") != clean_r:
                fsm["rbi_secondary_complaint_ref"] = clean_r
                changed = True

    if extracted["cms_cases"]:
        fsm["rbi_cms_case_id"] = extracted["cms_cases"][0]

    if changed:
        temp_fsm = FSM_FILE.with_suffix(".tmp")
        with open(temp_fsm, "w", encoding="utf-8") as f:
            json.dump(fsm, f, indent=2)
        temp_fsm.replace(FSM_FILE)
        print(f"✅ Atomically updated FSM state from {source_file}")

    return True


def main():
    if len(sys.argv) < 2:
        print("Usage: dispatch_parser.py <email_file.txt|email_file.json>", file=sys.stderr)
        sys.exit(1)

    target_path = Path(sys.argv[1]).resolve()
    if not target_path.exists():
        print(f"❌ Input file not found: {target_path}", file=sys.stderr)
        sys.exit(1)

    try:
        if target_path.suffix.lower() == ".json":
            with open(target_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            content = f"{data.get('subject', '')}\n{data.get('body', '')}\n{data.get('preview', '')}"
        else:
            content = target_path.read_text(encoding="utf-8", errors="ignore")

        extracted = parse_text_content(content)
        print(f"🔍 Extracted Entities from {target_path.name}:")
        print(f"   • Bank Cases: {extracted['bank_cases']}")
        print(f"   • RBI Complaints: {extracted['rbi_complaints']}")
        print(f"   • CMS Cases: {extracted['cms_cases']}")
        print(f"   • Regulatory Clauses: {extracted['clauses']}")

        ok = update_fsm_atomic(extracted, target_path.name)
        sys.exit(0 if ok else 1)
    except Exception as e:
        print(f"❌ Parser failure: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
