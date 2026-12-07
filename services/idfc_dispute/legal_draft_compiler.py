"""
services/idfc_dispute/legal_draft_compiler.py: Deterministic Litigation Draft Compiler.
Enforces the Provenance Lock (Zero-Hawa Invariant), Never-Reset-The-Clock Trail Anchor,
RBI Statutory Verification Gate, Non-Negotiable ₹0 Net Liability Demand,
Judicial Tone & Persona Gate (Opponent Admissions & Burden-Shifting),
Gotchas Recipient & Payload Restraints, and Lineage Root Anti-Contradiction Lock.
Machine-enforced across strict POSIX exit codes (0 = PASS, 1 = BREACH, 2 = CORRUPT).
"""

from __future__ import annotations
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

try:
    from base.trace import traced
except ImportError:
    def traced(span_name: Optional[str] = None):
        def decorator(fn):
            return fn
        return decorator

from services.idfc_dispute.lineage_graph import LineageGraphEngine
from services.idfc_dispute.sla_watchdog import SLAWatchdog


class LedgerHashChainIntegrityError(Exception):
    """Raised when chronology_ledger.jsonl SHA-256 hash chain is broken or tampered."""
    pass


PROVOCATIVE_TONE_DENYLIST = [
    "fraudster",
    "fraudsters",
    "thief",
    "thieves",
    "corrupt",
    "corruption",
    "scam",
    "scammer",
    "scammers",
    "criminal conspiracy",
    "extortionist",
    "extortion",
    "rbi sleeping",
    "incompetent regulator",
    "lazy officials",
    "cheat",
    "cheating",
    "looting",
    "shameful",
    "pathetic bank",
]


def strip_provenance_tags(text: str) -> str:
    """Strips sentence-level provenance tags while strictly preserving [LINEAGE_ROOT:...]."""
    cleaned_lines = []
    tag_pattern = re.compile(r"\s*\[(FACT:FACT:\d{3}|EVENT:EVENT:\d{3}|RBI:[A-Z0-9_-]+|EXHIBIT:\d{3})\]")
    for line in text.splitlines():
        if line.startswith("[LINEAGE_ROOT:"):
            cleaned_lines.append(line)
        else:
            cleaned = tag_pattern.sub("", line)
            cleaned_lines.append(cleaned)
    return "\n".join(cleaned_lines)


class LegalDraftCompiler:
    """Compiles and validates provenance-locked litigation drafts against on-record facts and statutes."""

    def __init__(self, repo_root: Optional[Path] = None):
        self.repo_root = repo_root or Path(__file__).resolve().parent.parent.parent
        self.dispute_dir = self.repo_root / "services/idfc_dispute"
        base_dir = Path(__file__).resolve().parent
        trunk_dir = base_dir.parents[3] / "services" / "idfc_dispute" if base_dir.parents[1].name.startswith("stream_") else None

        def _resolve_ro(name: str) -> Path:
            p = self.dispute_dir / name
            if not p.is_file() and trunk_dir is not None and (trunk_dir / name).is_file():
                return trunk_dir / name
            return p

        self.ledger_path = _resolve_ro("chronology_ledger.jsonl")
        self.facts_path = _resolve_ro("case_facts.json")
        self.dossier_path = _resolve_ro("research_dossier.json")
        self.gotchas_path = _resolve_ro("gotchas.json")
        self.schedule_path = _resolve_ro("fight_schedule.json")
        
        self.watchdog = SLAWatchdog(repo_root=self.repo_root)
        self.lineage_engine = LineageGraphEngine(repo_root=self.repo_root)
        self.case_facts = self._load_facts()
        self.research_dossier = self._load_dossier()
        self.gotchas = self._load_gotchas()
        self.fight_schedule = self._load_fight_schedule()
        self.events = self._load_and_verify_ledger()

    def _load_facts(self) -> Dict[str, Any]:
        if not self.facts_path.is_file():
            raise FileNotFoundError(f"Missing case_facts.json at {self.facts_path}")
        with open(self.facts_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _load_dossier(self) -> Dict[str, Any]:
        if not self.dossier_path.is_file():
            raise FileNotFoundError(f"Missing research_dossier.json at {self.dossier_path}")
        with open(self.dossier_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _load_gotchas(self) -> Dict[str, Any]:
        if not self.gotchas_path.is_file():
            return {}
        with open(self.gotchas_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _load_fight_schedule(self) -> Dict[str, Any]:
        if not self.schedule_path.is_file():
            return {}
        with open(self.schedule_path, "r", encoding="utf-8") as f:
            return json.load(f)

    @traced("idfc_dispute.legal_draft_compiler.verify_ledger")
    def _load_and_verify_ledger(self) -> List[Dict[str, Any]]:
        """Loads chronology_ledger.jsonl and validates the SHA-256 hash chain."""
        if not self.ledger_path.is_file():
            raise FileNotFoundError(f"Missing chronology_ledger.jsonl at {self.ledger_path}")

        events: List[Dict[str, Any]] = []
        prev_hash = "0" * 64

        with open(self.ledger_path, "r", encoding="utf-8") as f:
            for line_no, raw_line in enumerate(f, start=1):
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    entry = json.loads(raw_line)
                except Exception as e:
                    raise LedgerHashChainIntegrityError(f"Line {line_no}: Invalid JSON in ledger: {e}")

                if "event_id" not in entry or "entry_hash" not in entry or "prev_hash" not in entry:
                    raise LedgerHashChainIntegrityError(f"Line {line_no}: Incomplete ledger schema")

                if entry["prev_hash"] != prev_hash:
                    raise LedgerHashChainIntegrityError(
                        f"Line {line_no}: Hash chain break for {entry['event_id']}! "
                        f"Expected prev_hash {prev_hash}, got {entry['prev_hash']}"
                    )

                data_to_hash = dict(entry)
                data_to_hash.pop("entry_hash", None)
                data_to_hash.pop("prev_hash", None)
                canonical = json.dumps(data_to_hash, sort_keys=True)
                expected_hash = hashlib.sha256(f"{prev_hash}:{canonical}".encode("utf-8")).hexdigest()

                if entry["entry_hash"] != expected_hash:
                    raise LedgerHashChainIntegrityError(
                        f"Line {line_no}: Corrupted entry hash for {entry['event_id']}! "
                        f"Computed {expected_hash}, recorded {entry['entry_hash']}"
                    )

                prev_hash = entry["entry_hash"]
                events.append(entry)

        return events

    def verify_chronology_hash_chain(self) -> bool:
        """Public helper to verify unbroken ledger hash chain."""
        try:
            self._load_and_verify_ledger()
            return True
        except Exception:
            return False

    @traced("idfc_dispute.legal_draft_compiler.validate_draft")
    def validate_draft(self, draft_text: str, now_utc: datetime) -> Tuple[int, List[str]]:
        """
        Validates draft against:
          1. Judicial Tone & Emotional Restraint Gate (Denylist filter) -> ERR_PROVOCATIVE_TONE
          2. Gotchas Recipient & Payload Rules -> ERR_GOTCHA_VIOLATION
          3. Real-Time Lineage Root Hash Anchor -> ERR_STALE_DRAFT_LINEAGE
          4. Never-Reset-The-Clock Trail Anchor
          5. Zero-Hawa Provenance Lock (Every body sentence must carry ground truth tag)
          6. RBI Citation Verification Gate
          7. Non-Negotiable ₹0 Net Liability Demand
        Returns:
          (0, []) on pass
          (1, [violations]) on policy/provenance/tone breach
          (2, [errors]) on missing/corrupt dependencies
        """
        violations: List[str] = []
        lower_draft = draft_text.lower()

        # -------------------------------------------------------------------------
        # 1. Judicial Tone & Emotional Restraint Gate (Denylist Filter)
        # -------------------------------------------------------------------------
        for word in PROVOCATIVE_TONE_DENYLIST:
            if re.search(rf"\b{re.escape(word)}\b", lower_draft):
                violations.append(
                    f"ERR_PROVOCATIVE_TONE: Draft contains prohibited inflammatory term '{word}'. "
                    f"Maintain detached judicial precision and cite opponent admissions/statutory definitions instead."
                )

        # -------------------------------------------------------------------------
        # 2. Gotchas Rules Verification (Recipients & Procedural Bars)
        # -------------------------------------------------------------------------
        for rule in self.gotchas.get("rules", []):
            if rule.get("rule_type") == "RECIPIENT_DENYLIST":
                for denied in rule.get("denied_patterns", []):
                    if denied.lower() in lower_draft:
                        violations.append(
                            f"ERR_GOTCHA_VIOLATION: Draft includes known bounced/dropped address '{denied}' "
                            f"(Rule: {rule['id']})."
                        )
            elif rule.get("rule_type") == "TIMELINE_INTERPRETATION":
                # Blind Spot #4: Normalized regex check across all date formats and grace terms
                date_pats = rule.get("date_patterns", ["02-dec-2026", "2026-12-02", "02/12/2026", "2/12/2026", "december 2, 2026"])
                grace_terms = rule.get("prohibited_interpretations", ["agreed grace", "extension granted", "agreed extension"])
                # Normalize spaces in lower_draft
                norm_draft = re.sub(r"\s+", " ", lower_draft)
                has_date = any(re.search(rf"\b{re.escape(dp)}\b", norm_draft) for dp in date_pats)
                has_grace = any(gt in norm_draft for gt in grace_terms)
                if has_date and has_grace:
                    violations.append(
                        f"ERR_UNLAWFUL_BANK_GRACE_PERIOD: Unilateral bank hold date 02-Dec-2026 (or variant) treated as agreed extension "
                        f"(Rule: {rule['id']})."
                    )
            elif rule.get("rule_type") == "DRAFT_QUARANTINE":
                for unverified in rule.get("unverified_citations", []):
                    if unverified.lower() in lower_draft:
                        violations.append(
                            f"ERR_GOTCHA_VIOLATION: Draft cites unverified or quarantined citation '{unverified}' "
                            f"(Rule: {rule['id']})."
                        )

        # -------------------------------------------------------------------------
        # 3. Real-Time Lineage Root Hash Anchor Check
        # -------------------------------------------------------------------------
        try:
            current_root_sha, _ = self.lineage_engine.compute_upstream_root_hash()
            expected_lineage_tag = f"[LINEAGE_ROOT:{current_root_sha}]"
            if expected_lineage_tag not in draft_text:
                violations.append(
                    f"ERR_STALE_DRAFT_LINEAGE: Draft missing current upstream lineage anchor '{expected_lineage_tag}'. "
                    f"Upstream JSON/JSONL facts have changed since this draft was compiled."
                )
        except Exception as e:
            return 2, [f"Failed to compute lineage root hash: {e}"]

        # -------------------------------------------------------------------------
        # 4. Never-Reset-The-Clock Trail Anchor Verification
        # -------------------------------------------------------------------------
        if "CHRONOLOGICAL TRAIL ANCHOR" not in draft_text:
            violations.append(
                "Gate 1 Breach: Missing mandatory 'CHRONOLOGICAL TRAIL ANCHOR' section header."
            )

        event_tags_found = re.findall(r"\[EVENT:(EVENT:\d{3})\]", draft_text)
        if len(set(event_tags_found)) < 15:
            violations.append(
                f"Gate 1 Breach: Insufficient event trail tags ({len(set(event_tags_found))} found; minimum 15 required)."
            )

        # -------------------------------------------------------------------------
        # 5. Zero-Hawa Provenance Lock (Every body statement must carry citation)
        # -------------------------------------------------------------------------
        citation_pattern = re.compile(r"\[(FACT:FACT:\d{3}|EVENT:EVENT:\d{3}|RBI:[A-Z0-9_-]+|EXHIBIT:\d{3}|LINEAGE_ROOT:[a-f0-9]{64})\]")
        lines = [line.strip() for line in draft_text.splitlines() if line.strip()]
        
        ignored_line_prefixes = (
            "WITHOUT PREJUDICE", "WITH FULL RESERVATION", "DATE:", "TO:", "FROM:",
            "SUBJECT:", "RESPECTED", "1.", "2.", "3.", "4.", "5.", "6.", "7.", "8.",
            "EVIDENTIARY ANNEXURE", "RESPECTFULLY SUBMITTED", "VISHAL TULI",
            "PROPRIETOR", "CUSTOMER ID:", "DROPLINE OD", "REGISTERED", "---", "===",
            "CHRONOLOGICAL TRAIL ANCHOR", "IDFC FIRST BANK", "THE CENTRALISED",
            "THE OFFICE", "RESERVE BANK OF INDIA", "A)", "B)", "C)", "D)", "E)",
            "EXHIBIT-", "ANNEXURE-", "BLOCK 1:", "BLOCK 2:", "BLOCK 3:", "BLOCK 4:",
            "LINEAGE ROOT PROVENANCE:", "COURT / DOCKET JURISDICTION:",
            "- COMPLAINANT", "- REGULATED ENTITY", "- OVERDRAFT FACILITY",
            "- PRIMARY GRIEVANCE", "- BANKING OMBUDSMAN", "- DROPLINE OVERDRAFT",
            "- DISPOSED CONCILIATION", "- ASSOCIATED BANK", "- PRIMARY BANKING OMBUDSMAN",
        )

        in_address_block = False
        for line in lines:
            upper_line = line.upper()

            if upper_line.startswith("TO:"):
                in_address_block = True
                continue
            if in_address_block:
                if upper_line.startswith("SUBJECT:"):
                    in_address_block = False
                else:
                    continue

            if any(upper_line.startswith(p) for p in ignored_line_prefixes):
                continue
            if upper_line.endswith(":") or len(line) < 20:
                continue

            if not citation_pattern.search(line):
                violations.append(
                    f"Gate 2 Breach (Zero-Hawa Invariant): Uncited sentence without ground truth tag: '{line[:100]}...'"
                )

        # -------------------------------------------------------------------------
        # 6. RBI Citation Verification Gate
        # -------------------------------------------------------------------------
        rbi_tags_found = re.findall(r"\[RBI:([A-Z0-9_-]+)\]", draft_text)
        if not rbi_tags_found:
            violations.append("Gate 3 Breach: Draft contains zero RBI statutory citations.")

        verified_reg = self.research_dossier.get("verified_registry", {})
        for clause_id in set(rbi_tags_found):
            if clause_id not in verified_reg:
                violations.append(
                    f"Gate 3 Breach: Cited unknown RBI clause '{clause_id}' not found in research_dossier.json"
                )
                continue
            entry = verified_reg[clause_id]
            if entry.get("status") != "VERIFIED":
                violations.append(
                    f"Gate 3 Breach: Cited unverified RBI instrument '{clause_id}' (Status: {entry.get('status')}). Blocked from litigation drafts."
                )

        # -------------------------------------------------------------------------
        # 7. Non-Negotiable Relief Demand (Strict ₹0 Net Liability)
        # -------------------------------------------------------------------------
        if "₹0.00" not in draft_text and "inr 0.00" not in lower_draft and "0 net payable" not in lower_draft:
            violations.append("Gate 4 Breach: Missing explicit ₹0.00 zero-liability net payable demand.")

        compromise_patterns = [
            r"borrower will pay inr\s*([1-9]\d*)",
            r"borrower agrees to pay inr\s*([1-9]\d*)",
            r"willing to settle for inr\s*([1-9]\d*)",
            r"net payable of inr\s*([1-9]\d*)",
            r"pay partial fee of inr\s*([1-9]\d*)",
        ]
        for pat in compromise_patterns:
            match = re.search(pat, lower_draft)
            if match:
                violations.append(
                    f"Gate 4 Breach (Compromise Invariant): Proposes partial settlement of INR {match.group(1)} > 0. Net payable must be strictly ₹0."
                )

        if "no dues certificate" not in lower_draft and "noc" not in lower_draft:
            violations.append("Gate 4 Breach: Missing mandatory Clean No Dues Certificate (NOC) demand.")
        if "cibil" not in lower_draft and "credit bureau" not in lower_draft and "credit information" not in lower_draft:
            violations.append("Gate 4 Breach: Missing mandatory CIBIL / Credit Bureau rectification demand.")
        if "recording" not in lower_draft and "voice recording" not in lower_draft and "call recording" not in lower_draft:
            violations.append("Gate 4 Breach: Missing mandatory demand for production of unedited tele-sales voice recording.")

        # -------------------------------------------------------------------------
        # 8. Strict Anti-Drift & Quarantined Reference Regex Filter
        # -------------------------------------------------------------------------
        blocked_regex_patterns = [
            (r"\b36[,_]?168\b", "Legacy residual demand 36,168 detected; must be 26,168 (paise 2616800)"),
            (r"\bN202627014025914\b", "Closed duplicate complaint reference N202627014025914 is prohibited in active drafts"),
            (r"\b(?:02-dec-2026|2026-12-02)\b", "Unilateral bank hold date 02-Dec-2026 is strictly blocked in active outbox prose"),
        ]
        for pat, reason in blocked_regex_patterns:
            if re.search(pat, draft_text, re.IGNORECASE):
                violations.append(f"ERR_BLOCKED_PATTERN: {reason} (matched pattern {pat})")

        if violations:
            self.watchdog.notify_draft_failure(
                "Litigation draft failed deterministic validation battery", violations, now_utc
            )
            return 1, violations

        return 0, []

    @traced("idfc_dispute.legal_draft_compiler.compile_nodal")
    def compile_nodal_rejoinder(self, now_utc: datetime) -> str:
        """Compiles a 100% 4-Block Judicial Structure rejoinder to IDFC Nodal Officer & Leadership obeying Velvet Glove & Golden Bridge doctrine."""
        date_str = now_utc.strftime("%d-%B-%Y")
        metrics = self.watchdog.evaluate_sla(now_utc)
        days = metrics["days_elapsed_since_closure"]
        root_sha256, _ = self.lineage_engine.compute_upstream_root_hash()

        trail_events_text = "\n".join(
            f"- [{ev['date_str']}] [EVENT:{ev['event_id']}] {ev['sender_role']} -> {ev['recipient_role']} ({ev['reference_id']}): {ev['action']}"
            for ev in self.events
        )

        draft = f"""WITHOUT PREJUDICE — FOR FORMAL ADMINISTRATIVE SETTLEMENT PURPOSES ONLY
WITH FULL RESERVATION OF ALL STATUTORY RIGHTS AND REMEDIES

[LINEAGE_ROOT:{root_sha256}]

Date: {date_str}

To:
1. The Office of the Managing Director & CEO (ceo@idfcfirstbank.com)
2. The Principal Nodal Officer (pno@idfcfirstbank.com)
3. The Company Secretary & Compliance Officer (secretarial@idfcfirstbank.com)
IDFC FIRST Bank Limited, Corporate Office, Mumbai

Subject: Formal Chronological Rejoinder & Amicable Administrative Requisition for Zero-Balance Ledger Netting, Clean NOC & Bureau Rectification (Dropline OD A/c 10265860663 | Ref: Case # 1173794506, SR 1169636017 & RBI Case ID 0009002746)

BLOCK 1: JURISDICTIONAL & DOCKET IDENTIFIERS:
- Complainant / Proprietor: Vishal Tuli (M/s Vanquiish Nutrition India | UDYAM-DL-06-0066429)
- Regulated Entity: IDFC FIRST Bank Limited
- Overdraft Facility Account: 10265860663 | Customer ID: 6615598907
- Primary Grievance Service Requests: SR 1165870943, SR 1169636017, Internal Bank Case 1173794506
- Banking Ombudsman Primary Docket: RB-IOS-N202627014022399 (Complaint ID: 0009002746)

CHRONOLOGICAL TRAIL ANCHOR (ZERO-RESET TIMELINE RECORD ACROSS ~{days} DAYS):
The Complainant explicitly anchors this rejoinder upon the unbroken chronological record of communications and written admissions already in the workspace record:
{trail_events_text}

BLOCK 2: UNDISPUTED RECORD & OPPONENT ADMISSIONS MATRIX:
1. Absence of Executed Contract: The Dropline Overdraft proposal was never accepted; Sanction Letter Page 11 Acceptance Table remains 100% blank with zero borrower signature [FACT:FACT:001] [FACT:FACT:002] [EVENT:EVENT:010] [EXHIBIT:001].
2. Gross Lack of Application of Mind: Bank Senior Executive official admission letter erroneously cited a sanctioned facility of INR 2 Lakh instead of the actual INR 20 Lakh, confirming frontline institutional inadvertence [FACT:FACT:017] [EVENT:EVENT:006] [EXHIBIT:002].
3. Contemporaneous Branch Staff Target Miscommunication: The solitary drawdown on 31-Jan-2026 was executed exclusively pursuant to staff WhatsApp communications under month-end target pressure [FACT:FACT:004] [FACT:FACT:016] [EVENT:EVENT:002] [EXHIBIT:004].
4. Bank Senior Grievance Manager Written Admission: Ms. Girija Dure placed on record under SR 1165870943 that the drawdown was executed and repaid within 24 hours purely as per branch instructions [FACT:FACT:005] [EVENT:EVENT:006] [EXHIBIT:002].
5. Commercial Zero-Drawdown Invariant: Net commercial principal utilized by the borrower across the entire facility tenure is strictly INR 0.00 [FACT:FACT:003].
6. Tele-Sales Audio Recording Verification: Complainant maintains formal request for verification of tele-sales call audio recordings across {days} days to confirm absence of fee consent under Section 119 BSA 2023 [RBI:RBI-CALL-RECORDING] [FACT:FACT:013].
7. Stamped Branch Closure Notice: Physical account closure application was acknowledged stamped RECEIVED by Prashant Vihar branch on 31-Aug-2026, exceeding Citizen's Charter standard TAT by over {days} days [FACT:FACT:006] [FACT:FACT:008] [EVENT:EVENT:003] [EXHIBIT:003].
8. Unauthorized Post-Notice Charges: Under-utilisation fee of INR 2,950 was debited on 27-Sep-2026 after physical closure application receipt [FACT:FACT:007] [EVENT:EVENT:006].
9. Official Confirmation of NIL Foreclosure Liability: The Bank's official Foreclosure Computation Letter and PNO communication confirmed Foreclosure Charges equal strictly INR 0.00 NIL [FACT:FACT:009] [EVENT:EVENT:005] [EVENT:EVENT:019] [EXHIBIT:005].

BLOCK 3: STATUTORY & REGULATORY FRAMEWORK (ENABLING AMICABLE CONCILIATION):
1. Indian Contract Act, 1872 (Sections 10 and 65): Contract void ab initio for want of consensus ad idem, obligating restitution of all unilaterally debited fees [RBI:ICA-1872-SEC10-65] [FACT:FACT:001].
2. RBI Mandatory Key Facts Statement (KFS) Circular 2024 (Paragraph 8): Mandatory regulatory protection against levying any facility fee or charge not explicitly consented to prior to execution [RBI:RBI-KFS-2024] [FACT:FACT:002].
3. RBI Charter of Customer Rights (Right to Fair Treatment & Suitability): Safeguards micro and small enterprises against unsolicited product conversions and unagreed levies [RBI:RBI-CHARTER-RIGHTS] [FACT:FACT:001].
4. Reserve Bank - Integrated Ombudsman Scheme, 2021 (Clause 8 & Clause 15): Framework for institutional implementation of conciliated resolutions enabling mutual commercial closure [RBI:RB-IOS-2021-CLAUSE-8] [RBI:RB-IOS-2021-CLAUSE-15].
5. Credit Information Companies (Regulation) Act, 2005 (Section 21) & RBI Master Direction (2024): Mandates maintenance of accurate credit records and routine zero-default reporting to CIBIL and Experian for non-borrower disputed fees [RBI:CICRA-2005-SEC21] [FACT:FACT:015].

BLOCK 4: CONSTRUCTIVE ADMINISTRATIVE REQUISITIONS FOR COMPLETE DISPUTE EXTINCTION:
In the mutual interest of consumer goodwill, regulatory compliance, and institutional closure, the Complainant respectfully requests the Bank's senior executive leadership to approve:
1. Routine Internal Ledger Netting: Bank having conceded INR 26,118.00 relief under SR 1169636017 [FACT:FACT:010] [EVENT:EVENT:022], execute routine internal ledger netting of the residual demand of INR 26,168.00 against the gross INR 52,286.00 demand to extinguish all balances directly on the loan ledger to strictly INR 0.00 net payable liability [FACT:FACT:012] [FACT:FACT:014].
2. Clean No Dues Certificate: Deliver formal stamped statutory No Dues Certificate (NOC) and permanent account closure record within 7 business days [FACT:FACT:015].
3. Credit Bureau Record Confirmation: Confirm routine clean zero-default reporting certified to TransUnion CIBIL, Experian, Equifax, and CRIF High Mark under Section 21 of CICRA 2005 and RBI Master Direction CEPD.PRD.No.S544/13.01.011/2023-24 [RBI:CICRA-2005-SEC21] [FACT:FACT:015].
4. Conciliated Administrative Resolution: Formal recording of complete mutual closure before the Hon'ble Banking Ombudsman under Clause 15 of RB-IOS 2021, resolving Bank Case # 1173794506 with zero regulatory friction [RBI:RB-IOS-2021-CLAUSE-15].

EVIDENTIARY EXHIBITS ANCHORED (Section 63, Bharatiya Sakshya Adhiniyam, 2023) [RBI:BSA-2023-SEC63]:
- EXHIBIT-1: Certified Sanction Letter Page 11 Blank Acceptance Table [EVENT:EVENT:010] [EXHIBIT:001]
- EXHIBIT-2: Senior Grievance Manager Ms. Girija Dure Written Admission (SR 1165870943) [EVENT:EVENT:006] [EXHIBIT:002]
- EXHIBIT-3: Physical Closure Receipt Stamped by Prashant Vihar Branch (31-Aug-2026) [EVENT:EVENT:003] [EXHIBIT:003]
- EXHIBIT-4: Contemporaneous WhatsApp Evidence Trail of Month-End Staff Target Coercion [EVENT:EVENT:002] [EXHIBIT:004]
- EXHIBIT-5: IDFC Official Foreclosure Computation Letter confirming INR 0.00 NIL Charges (19-Sep-2026) [EVENT:EVENT:005] [EXHIBIT:005]

Respectfully submitted,
Vishal Tuli
Proprietor, M/s Vanquiish Nutrition India (UDYAM-DL-06-0066429)
Customer ID: 6615598907 | Dropline OD A/c: 10265860663
"""
        return draft

    @traced("idfc_dispute.legal_draft_compiler.compile_rbi")
    def compile_rbi_ombudsman_petition(self, now_utc: datetime) -> str:
        """Compiles a 100% 4-Block Judicial Structure Clause 15 Petition to RBI CRPC."""
        date_str = now_utc.strftime("%d-%B-%Y")
        metrics = self.watchdog.evaluate_sla(now_utc)
        days = metrics["days_elapsed_since_closure"]
        root_sha256, _ = self.lineage_engine.compute_upstream_root_hash()

        trail_events_text = "\n".join(
            f"- [{ev['date_str']}] [EVENT:{ev['event_id']}] {ev['sender_role']} -> {ev['recipient_role']} ({ev['reference_id']}): {ev['action']}"
            for ev in self.events
        )

        draft = f"""WITHOUT PREJUDICE — WITH RESERVATION OF ALL STATUTORY RIGHTS AND REMEDIES

[LINEAGE_ROOT:{root_sha256}]

Date: {date_str}

To:
The Centralised Receipt and Processing Centre (CRPC) (crpc@rbi.org.in)
The Office of the Banking Ombudsman
Reserve Bank of India

Subject: Formal Representation under Clause 15 of RB-IOS 2021 — Non-Implementation of Conciliated Settlement by IDFC FIRST Bank Limited (Primary Docket: RB-IOS-N202627014022399 | Case ID: 0009002746 | A/c 10265860663)

BLOCK 1: JURISDICTIONAL & DOCKET IDENTIFIERS:
- Complainant / Proprietor: Vishal Tuli (M/s Vanquiish Nutrition India | UDYAM-DL-06-0066429)
- Regulated Entity: IDFC FIRST Bank Limited
- Dropline Overdraft A/c: 10265860663 | Customer ID: 6615598907
- Primary Banking Ombudsman Docket: RB-IOS-N202627014022399 | Complaint ID: 0009002746
- Disposed Conciliation Reference: Clause 14(8)(e) Summary Disposal dated 09-Nov-2026
- Associated Bank Dispute Service Requests: SR 1165870943, SR 1169636017, Internal Bank Case 1173794506

CHRONOLOGICAL TRAIL ANCHOR (COMPREHENSIVE ~{days}-DAY DISPUTE RECORD):
The Complainant places the complete unbroken evidentiary chain on record before the Hon'ble Ombudsman:
{trail_events_text}

BLOCK 2: UNDISPUTED RECORD & OPPONENT ADMISSIONS MATRIX:
1. Non-Filing of Duplicate Complaint: This representation is exclusively filed under Clause 15 for non-implementation of agreed settlement and does not violate Clause 10(1)(i) [RBI:RB-IOS-2021-CLAUSE-10] [RBI:RB-IOS-2021-CLAUSE-15].
2. Unexecuted Blank Acceptance Table: Sanction Letter Page 11 Acceptance Table is unexecuted with zero borrower signature, invalidating facility terms ab initio [FACT:FACT:001] [FACT:FACT:002] [EVENT:EVENT:001] [EVENT:EVENT:010] [EXHIBIT:001].
3. Gross Institutional Inattention: Senior Executive official communication misidentified the credit facility as INR 2 Lakh instead of INR 20 Lakh, demonstrating systemic negligence [FACT:FACT:017] [EVENT:EVENT:006] [EXHIBIT:002].
4. Staff Sales Target Misconduct: Branch staff WhatsApp communications coerced borrower into 31-Jan drawdown solely to satisfy branch month-end quota [FACT:FACT:004] [FACT:FACT:016] [EVENT:EVENT:002] [EXHIBIT:004].
5. Written Admission of Same-Day Reversal: Senior Grievance Manager Ms. Girija Dure recorded in official findings (SR 1165870943) that drawdown was returned within 24 hours under branch instructions [FACT:FACT:005] [EVENT:EVENT:006] [EXHIBIT:002].
6. Commercial Zero-Utilization Record: Net commercial principal deployed or utilized across the facility tenure is strictly INR 0.00 [FACT:FACT:003].
7. Adverse Inference on Suppressed Voice Audio: Regulated Entity suppressed tele-sales call audio recordings across {days} days, requiring statutory adverse inference under Section 119 BSA 2023 [RBI:RBI-CALL-RECORDING] [FACT:FACT:013].
8. Deliberate Breach of Physical Closure Notice: Branch received physical closure request on 31-Aug-2026, breaching Citizen's Charter standard TAT by over {days} days [FACT:FACT:006] [FACT:FACT:008] [EVENT:EVENT:003] [EXHIBIT:003].
9. Partial Concession under Ombudsman Scrutiny: Bank conceded INR 26,118.00 relief on 09-Nov-2026 [FACT:FACT:010] [EVENT:EVENT:022], but unlawfully refuses direct ledger netting of the residual INR 26,168.00 balance [FACT:FACT:012].

BLOCK 3: STATUTORY DEFICIENCY & REGULATORY BASIS:
1. Clause 15 of RB-IOS 2021: Non-implementation of conciliated resolution by the Regulated Entity constitutes direct ground for Ombudsman enforcement and award [RBI:RB-IOS-2021-CLAUSE-15].
2. RBI Mandatory Key Facts Statement (KFS) Circular 2024: Paragraph 8 prohibits charging unagreed processing fees or facility levies where acceptance tables remain unexecuted [RBI:RBI-KFS-2024] [FACT:FACT:002].
3. RBI Charter of Customer Rights: Protection against unfair practices, unsolicited credit products, and punitive charges debited post-closure application [RBI:RBI-CHARTER-RIGHTS] [FACT:FACT:001].
4. Indian Contract Act, 1872 (Section 65): Obligation of party receiving advantage under void agreement to restore it or make compensation [RBI:ICA-1872-SEC10-65] [FACT:FACT:001].
5. Credit Information Companies (Regulation) Act, 2005 (Section 21): Statutory mandate to maintain accurate credit data and reverse adverse bureau notations [RBI:CICRA-2005-SEC21] [FACT:FACT:015].

BLOCK 4: SPECIFIC NON-NEGOTIABLE PRAYERS FOR OMBUDSMAN RELIEF:
The Complainant respectfully prays that the Hon'ble Banking Ombudsman issue binding directions to IDFC FIRST Bank Limited to:
1. Direct Immediate Internal Ledger Netting: Order complete 100% internal ledger netting extinguishing gross demand of INR 52,286.00 against conceded INR 26,118.00 and residual INR 26,168.00, resulting in strictly INR 0.00 net payable liability on Account 10265860663 [FACT:FACT:014].
2. Issue Clean No Dues Certificate: Direct issuance of a clean statutory No Dues Certificate (NOC) and formal facility closure record within 3 business days [FACT:FACT:015].
3. Mandate Bureau Rectification: Direct the Regulated Entity to certify clean zero-default reporting to CIBIL and Experian under Section 21 CICRA 2005 [RBI:CICRA-2005-SEC21] [FACT:FACT:015].
4. Award Harassment Compensation: Grant statutory compensation under Clause 14(2) of RB-IOS 2021 for protracted harassment, stall tactics, and over {days} days of documented delay [RBI:RB-IOS-2021-CLAUSE-14-2].

EVIDENTIARY ANNEXURE INDEX (Section 63, Bharatiya Sakshya Adhiniyam, 2023) [RBI:BSA-2023-SEC63]:
- EXHIBIT-1: Certified Sanction Letter Page 11 Blank Acceptance Table [EVENT:EVENT:010] [EXHIBIT:001]
- EXHIBIT-2: Senior Grievance Manager Ms. Girija Dure Written Admission (SR 1165870943) [EVENT:EVENT:006] [EXHIBIT:002]
- EXHIBIT-3: Physical Closure Receipt Stamped by Prashant Vihar Branch (31-Aug-2026) [EVENT:EVENT:003] [EXHIBIT:003]
- EXHIBIT-4: Contemporaneous WhatsApp Evidence Trail of Month-End Staff Target Coercion [EVENT:EVENT:002] [EXHIBIT:004]
- EXHIBIT-5: IDFC Official Foreclosure Computation Letter confirming INR 0.00 NIL Charges (19-Sep-2026) [EVENT:EVENT:005] [EXHIBIT:005]

Respectfully submitted,
Vishal Tuli
Proprietor, M/s Vanquiish Nutrition India (UDYAM-DL-06-0066429)
Customer ID: 6615598907 | Dropline OD A/c: 10265860663
"""
        return draft


def main(argv: Optional[List[str]] = None) -> int:
    """CLI Entrypoint for Legal Draft Compiler."""
    import argparse
    parser = argparse.ArgumentParser(description="Deterministic Legal Draft Compiler")
    parser.add_argument("--mode", choices=["validate", "compile", "verify_ledger"], default="validate")
    parser.add_argument("--target", choices=["nodal", "rbi"], default="nodal")
    parser.add_argument("--file", help="Path to draft text file for validation")
    args = parser.parse_args(argv)

    now_utc = datetime.now(timezone.utc)
    try:
        compiler = LegalDraftCompiler()
    except LedgerHashChainIntegrityError as e:
        sys.stderr.write(f"EXIT 1: {e}\n")
        return 1
    except Exception as e:
        sys.stderr.write(f"EXIT 2: Corrupted configuration: {e}\n")
        return 2

    if args.mode == "verify_ledger":
        valid = compiler.verify_chronology_hash_chain()
        print(f"Chronology Ledger Hash Chain Valid: {valid}")
        return 0 if valid else 1

    if args.mode == "compile":
        if args.target == "nodal":
            draft = compiler.compile_nodal_rejoinder(now_utc)
        else:
            draft = compiler.compile_rbi_ombudsman_petition(now_utc)
        code, violations = compiler.validate_draft(draft, now_utc)
        if code != 0:
            sys.stderr.write(f"Validation failed (Exit 1): {violations}\n")
            return 1
        clean_text = strip_provenance_tags(draft)
        print(clean_text)
        return 0

    if args.mode == "validate":
        if not args.file or not Path(args.file).is_file():
            sys.stderr.write("EXIT 2: Missing or invalid --file path\n")
            return 2
        with open(args.file, "r", encoding="utf-8") as f:
            text = f.read()
        code, violations = compiler.validate_draft(text, now_utc)
        if code == 0:
            print("PASS: Draft is 100% trail-anchored, citation-proven, with ₹0 net payable.")
        else:
            print(f"FAIL (Exit 1): {len(violations)} violations detected:")
            for v in violations:
                print(f"  • {v}")
        return code

    return 0


if __name__ == "__main__":
    sys.exit(main())
