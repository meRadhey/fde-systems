"""
services/idfc_dispute/sovereign_voice_validator.py: Deterministic Machine-Enforced Linter for Google Sovereign Legal Voice.
Ensures zero emotional triggers, zero provocation, and 100% statutory precision across 11 deterministic valves
(Valves 1-8 for text drafts, Valves 1-11 for full outbound HTML email & 8-PDF evidence packages).
"""

from __future__ import annotations
from email.utils import getaddresses, parseaddr
import html
from pathlib import Path
import re
from typing import List, Optional, Tuple


BANNED_PROVOCATIVE_TERMS = [
    "fraud",
    "looting",
    "loot",
    "scam",
    "jail",
    "extortion",
    "chor",
    "cheat",
    "criminal",
    "dhamki",
    "destroy your reputation",
    "drag your ceo",
    "drag you to court",
    "pay me or else",
    "we will expose you",
]

BANNED_PROVOCATIVE_PATTERNS = [
    (r"\bfraud\w*\b", "fraud*"),
    (r"\bloot\w*\b", "loot*"),
    (r"\bscam\w*\b", "scam*"),
    (r"\bextort\w*\b", "extort*"),
    (r"\bcheat\w*\b", "cheat*"),
    (r"\bblackmail\w*\b", "blackmail*"),
    (r"\bcriminals?\b", "criminal*"),
    (r"\bdhamki\w*\b", "dhamki*"),
    (r"\b(?:thief|thieves|robber\w*)\b", "thief/robber*"),
    (r"\b(?:media\s+trial|criminal\s+court)\b", "media trial / criminal court"),
]

HOSTILE_ULTIMATUM_PATTERNS = [
    r"\b(?:1|2|6|12|24|48)\s*[- ]?(?:hour|hr)s?\s*(?:or\s+else|ultimatum)\b",
    r"\bfinal\s+ultimatum\b",
    r"\bpay\s+immediately\s+or\s+(?:else|face)\b",
]

INVISIBLE_CHAR_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff\u00ad]")
EMAIL_SYNTAX_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

MANDATORY_STATUTORY_ANCHORS = [
    ("Section 10", "Indian Contract Act, 1872 (Section 10 consensus ad idem)"),
    ("SR 1165870943", "Bank Senior Grievance Manager Written Admission (SR 1165870943)"),
    ("14(8)(e)", "Reserve Bank Integrated Ombudsman Scheme (Clause 14(8)(e) Conciliation)"),
    ("Clause 15", "Reserve Bank Integrated Ombudsman Scheme (Clause 15 Non-Compliance)"),
    ("Consumer Protection Act", "Consumer Protection Act, 2019 (Section 2(11) Deficiency of Service)"),
    ("Citizen's Charter", "Citizen's Charter (15-day Standard Closure TAT)"),
]

MANDATORY_ACCOUNT_IDENTIFIERS = [
    "10265860663",  # Dropline OD Account
    "6615598907",   # Customer ID
    "52,286",       # Gross Disputed Fee Sum
    "16,118",       # Bank Conceded Charge Reversal
    "10,000",       # Bank Conceded Cash Compensation
    "36,108",       # Disputed Residual Processing Fee
    "1169636017",   # Bank Written Concession SR Number (09-Nov-2026)
]

CANONICAL_EVIDENCE_PDFS = [
    "ANNEXURE-A1_Unexecuted_Sanction_Terms.pdf",
    "ANNEXURE-A2_WhatsApp_Staff_Admission_SR1167670345.pdf",
    "ANNEXURE-A3_IDFC_Account_Statement_Zero_Principal.pdf",
    "ANNEXURE-A4_Comprehensive_Dispute_Dossier_19-Oct-2026.pdf",
    "Exhibit_1_Sanction_Letter_Blank_Acceptance_Table.pdf",
    "Exhibit_2_Bank_Senior_Grievance_Manager_Written_Admission.pdf",
    "Exhibit_3_Branch_Stamped_Closure_Application_31Aug2026.pdf",
    "Exhibit_4_Contemporaneous_Target_Coercion_Evidence_Trail.pdf",
]

BANNED_RECIPIENTS = {"compliance@idfcfirstbank.com"}


def _normalize_text(raw: str) -> str:
    """Strip invisible zero-width/bidi obfuscation characters and normalize non-breaking spaces."""
    cleaned = INVISIBLE_CHAR_RE.sub("", raw)
    return cleaned.replace("\u00a0", " ")


def _strip_html(html_body: str) -> str:
    """Strip script/style blocks and HTML tags, returning unescaped plain text."""
    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html_body, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = _normalize_text(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_email(raw: str) -> str:
    """Normalize a single recipient string to its lowercase email address."""
    _, addr = parseaddr(raw)
    return (addr or raw).strip().lower()


def _extract_emails(recipients: Optional[List[str]], field_name: str, violations: List[str]) -> List[str]:
    """Parse recipient list safely, blocking CRLF injection, comma-smuggling, and invalid addresses."""
    parsed: List[str] = []
    for raw in recipients or []:
        if not isinstance(raw, str) or not raw.strip():
            continue
        if "\r" in raw or "\n" in raw or "\x00" in raw:
            violations.append(
                f"Valve 11 Breach: Control/CRLF header injection detected in {field_name}."
            )
            continue
        addrs = getaddresses([raw])
        if not addrs:
            violations.append(
                f"Valve 11 Breach: Unparseable recipient '{raw}' in {field_name}."
            )
            continue
        for _, addr in addrs:
            norm = addr.strip().lower()
            if not norm or not EMAIL_SYNTAX_RE.match(norm):
                violations.append(
                    f"Valve 11 Breach: Malformed recipient address '{raw}' in {field_name}."
                )
                continue
            parsed.append(norm)
    return parsed


class SovereignVoiceValidationError(ValueError):
    """Raised when a draft violates the Google Sovereign Legal Voice standard."""
    pass


class SovereignVoiceValidator:
    """Deterministic 11-Valve Validator for Legal & Regulatory Communications."""

    @classmethod
    def _collect_draft_violations(cls, text: str, is_bank_settlement: bool = True) -> List[str]:
        if not isinstance(text, str) or not text.strip():
            return ["Valve 1 Breach: Draft text is empty or non-string."]

        normalized_text = _normalize_text(text)
        violations: List[str] = []
        lower_text = normalized_text.lower()

        # Valve 1: Emotional & Provocative Adjectives Filter (exact + inflected stems)
        matched_terms = set()
        for term in BANNED_PROVOCATIVE_TERMS:
            pattern = r"\b" + re.escape(term) + r"\b"
            if re.search(pattern, lower_text):
                matched_terms.add(term)
                violations.append(
                    f"Valve 1 Breach: Contains provocative/retaliatory term '{term}'. Use objective statutory language."
                )
        for pat, label in BANNED_PROVOCATIVE_PATTERNS:
            m = re.search(pat, lower_text)
            if m and m.group(0) not in matched_terms:
                violations.append(
                    f"Valve 1 Breach: Contains provocative/retaliatory variant '{m.group(0)}' ({label}). Use objective statutory language."
                )

        # Valve 2: Privileged Settlement Shield ('WITHOUT PREJUDICE' & Reservation of Rights)
        if is_bank_settlement:
            if "without prejudice" not in lower_text:
                violations.append("Valve 2 Breach: Missing statutory 'WITHOUT PREJUDICE' privileged negotiation header.")
            has_reservation = (
                "reservation of all" in lower_text
                or "reservation of rights" in lower_text
                or "rights reserved" in lower_text
                or "rights are reserved" in lower_text
            )
            if not has_reservation:
                violations.append("Valve 2 Breach: Missing express 'Reservation of Rights' legal privilege anchor.")

        # Valve 3: Mandatory Statutory Anchors
        for anchor, desc in MANDATORY_STATUTORY_ANCHORS:
            if anchor.lower() not in lower_text:
                violations.append(f"Valve 3 Breach: Missing mandatory statutory anchor '{desc}'.")

        # Valve 4: Exact Account & Customer IDs
        for ident in MANDATORY_ACCOUNT_IDENTIFIERS:
            if ident not in normalized_text:
                violations.append(f"Valve 4 Breach: Missing verified ground-truth identifier '{ident}'.")

        # Valve 5: De-escalation & Golden Bridge (Must grant reasonable business days)
        if (
            "24 hours or else" in lower_text
            or "24-hour ultimatum" in lower_text
            or any(re.search(pat, lower_text) for pat in HOSTILE_ULTIMATUM_PATTERNS)
        ):
            violations.append(
                "Valve 5 Breach: Hostile short ultimatum detected. Must offer institutional administrative window (e.g., 7 business days)."
            )

        # Valve 6: Credit Bureau Protection (CICRA 2005 / CIBIL / Experian Clean Slate)
        if is_bank_settlement:
            if not ("cibil" in lower_text or "credit information" in lower_text or "cicra" in lower_text):
                violations.append("Valve 6 Breach: Missing mandatory Credit Bureau (CIBIL/CICRA 2005) clean-slate protection mandate.")

        # Valve 7: Persistent Deficiency & 84-day Citizen's Charter TAT Breach
        if is_bank_settlement:
            if "citizen's charter" not in lower_text or "84 days" not in lower_text:
                violations.append("Valve 7 Breach: Missing 84-day Citizen's Charter TAT breach and Consumer Protection Act deficiency anchor.")

        # Valve 8: Evidentiary Integrity & Cryptographic Chain of Custody Anchor
        if "annexure" not in lower_text and "exhibit" not in lower_text:
            violations.append("Valve 8 Breach: Missing formal Evidentiary Annexure/Exhibit schedule.")

        return violations

    @classmethod
    def validate_draft(cls, text: str, is_bank_settlement: bool = True) -> Tuple[bool, List[str]]:
        violations = cls._collect_draft_violations(text, is_bank_settlement=is_bank_settlement)

        if violations:
            raise SovereignVoiceValidationError("Sovereign Legal Voice Validation Failed:\n" + "\n".join(violations))

        return True, ["All 8 Sovereign Legal Voice Valves Green"]

    @classmethod
    def validate_email_package(
        cls,
        html_body: str,
        attachments: List[str],
        to_recipients: List[str],
        cc_recipients: Optional[List[str]] = None,
        bcc_recipients: Optional[List[str]] = None,
        is_rbi: bool = False,
    ) -> Tuple[bool, List[str]]:
        """Enforce all 11 deterministic valves on outbound HTML emails, attachments, and recipients."""
        if not isinstance(html_body, str) or not html_body.strip():
            raise SovereignVoiceValidationError("Sovereign Legal Voice Validation Failed:\nValve 9 Breach: HTML body is empty.")

        stripped_text = _strip_html(html_body)
        violations = cls._collect_draft_violations(stripped_text, is_bank_settlement=True)

        # Valve 9: Rich HTML Table Structure, Zero Script Tags & >= 6 Inline Evidence Images
        if re.search(r"<script\b", html_body, flags=re.IGNORECASE):
            violations.append("Valve 9 Breach: Executable <script> tag is strictly prohibited in outbound legal HTML.")
        missing_tags = [
            tag for tag in ("<table", "<tr", "<td")
            if not re.search(rf"{tag}\b", html_body, flags=re.IGNORECASE)
        ]
        if missing_tags:
            violations.append(
                f"Valve 9 Breach: HTML body missing mandatory structured table tags: {', '.join(missing_tags)}."
            )
        inline_images = re.findall(r"""(?:data:image/|src\s*=\s*["']cid:[^"']+)""", html_body, flags=re.IGNORECASE)
        if len(inline_images) < 6:
            violations.append(
                f"Valve 9 Breach: HTML body has {len(inline_images)} inline image(s); minimum 6 required (data:image/ or src=\"cid:\")."
            )

        # Valve 10: All 8 Canonical Evidence PDFs Attached (and zero non-PDF attachments)
        cleaned_attachments = [att.strip() for att in (attachments or []) if isinstance(att, str) and att.strip()]
        non_pdf = [Path(att).name for att in cleaned_attachments if not att.lower().endswith(".pdf")]
        if non_pdf:
            violations.append(
                f"Valve 10 Breach: Non-PDF attachment(s) prohibited: {', '.join(non_pdf)}."
            )
        attached_basenames = {Path(att).name for att in cleaned_attachments}
        missing_pdfs = [pdf for pdf in CANONICAL_EVIDENCE_PDFS if pdf not in attached_basenames]
        if missing_pdfs:
            violations.append(
                f"Valve 10 Breach: Missing {len(missing_pdfs)} canonical evidence PDF(s): {', '.join(missing_pdfs)}."
            )

        # Valve 11: Hard Recipient & Routing Contract
        to_addrs = _extract_emails(to_recipients, "to_recipients", violations)
        cc_addrs = _extract_emails(cc_recipients, "cc_recipients", violations)
        bcc_addrs = _extract_emails(bcc_recipients, "bcc_recipients", violations)
        all_addrs = to_addrs + cc_addrs + bcc_addrs

        if not to_addrs:
            violations.append("Valve 11 Breach: to_recipients cannot be empty.")

        for banned in sorted(BANNED_RECIPIENTS):
            if banned in all_addrs:
                violations.append(
                    f"Valve 11 Breach: Banned gateway '{banned}' is prohibited in all recipient fields."
                )

        if "crpc@rbi.org.in" in cc_addrs or "crpc@rbi.org.in" in bcc_addrs:
            violations.append(
                "Valve 11 Breach: 'crpc@rbi.org.in' is strictly forbidden in cc_recipients/bcc_recipients."
            )

        if is_rbi:
            if "crpc@rbi.org.in" not in to_addrs:
                violations.append(
                    "Valve 11 Breach: RBI submission (is_rbi=True) requires 'crpc@rbi.org.in' in to_recipients."
                )
        else:
            for required_prefix in ("ceo@", "pno@", "secretarial@"):
                if not any(addr.startswith(required_prefix) for addr in to_addrs):
                    violations.append(
                        f"Valve 11 Breach: Bank escalation (is_rbi=False) requires '{required_prefix}*' in to_recipients."
                    )

        if violations:
            raise SovereignVoiceValidationError("Sovereign Legal Voice Validation Failed:\n" + "\n".join(violations))

        return True, ["All 11 Sovereign Legal Voice & Evidence Valves Green"]


def main() -> None:
    import argparse
    import sys
    from pathlib import Path

    parser = argparse.ArgumentParser(
        description="Deterministic Sovereign Legal Voice Validator (8 Valves)"
    )
    parser.add_argument("target_file", nargs="?", help="Path to text/markdown draft to validate")
    parser.add_argument("--rbi", action="store_true", help="Validate as RBI petition instead of bank settlement")
    args = parser.parse_args()

    if not args.target_file:
        parser.print_help(sys.stderr)
        sys.exit(2)

    path = Path(args.target_file)
    if not path.exists():
        print(f"❌ Input file not found: {path}", file=sys.stderr)
        sys.exit(1)

    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
        valid, msgs = SovereignVoiceValidator.validate_draft(text, is_bank_settlement=not args.rbi)
        print("✅ " + "\n✅ ".join(msgs))
        sys.exit(0)
    except SovereignVoiceValidationError as e:
        print(f"❌ {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

