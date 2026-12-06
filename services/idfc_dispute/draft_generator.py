"""
services/idfc_dispute/draft_generator.py: Deterministic Regulatory & Bank Notice Generation Engine.
Constructs unassailable legal communications strictly compliant with the Google Sovereign Legal Voice.
Machine-enforced across 8 deterministic valves by SovereignVoiceValidator.
"""

from __future__ import annotations
from datetime import datetime
from services.idfc_dispute.sovereign_voice_validator import SovereignVoiceValidator


MATH_BREAKDOWN_TEXT = """
3. DISPUTED LEDGER BREAKDOWN & REGULATORY MATH:
The financial math governing Account No. 10265860663 is fully evidenced by the Bank's own statements and contemporaneous written admissions (SR 1169636017 dated 09-Nov-2026):
- Processing Fee: Demand INR 36,108.00 | Conceded: INR 0.00 (Refused) | Residual Disputed: INR 36,108.00 (Sanction Letter Page 11 is 100% BLANK; void ab initio under Section 10/65 Indian Contract Act & RBI KFS Circular)
- Facility Charges: Demand INR 3,611.00 | Conceded: INR 3,611.00 (Reversed pursuant to Ombudsman finding) | Residual: INR 0.00
- Under-utilisation Fee: Demand INR 2,950.00 | Conceded: INR 2,950.00 (Reversed; stealth debit post-closure notice) | Residual: INR 0.00
- Bundled Insurance: Demand INR 9,557.00 | Conceded: INR 9,557.00 (Reversed; compulsory bundling without COI) | Residual: INR 0.00
- Stamp Duty: Demand INR 60.00 | Conceded: INR 0.00 (Refused) | Residual Disputed: INR 60.00 (Ancillary levy on unexecuted contract)
- Cash Compensation (Deficiency/Delay): Conceded: INR 10,000.00 (Awarded by Bank pursuant to Clause 14(8)(e))
- TOTAL FINANCIAL MATH: Total Demand INR 52,286.00 | Conceded Relief: INR 26,118.00 (comprising INR 16,118.00 fee reversals + INR 10,000.00 cash compensation) | Residual Demand INR 36,168.00 (Processing Fee INR 36,108.00 + Stamp Duty INR 60.00) | Net Principal Utilization across lifetime: INR 0.00.

REJECTION OF EXTERNAL PAYOUT & DIRECT INTERNAL NETTING MANDATE:
The Regulated Entity conceded relief of INR 26,118.00 on 09-Nov-2026 (ref: SR 1169636017) but demanded external bank account details for a standalone payout while leaving the unexecuted residual processing fee of INR 36,108.00 (+ INR 60 stamp duty = INR 36,168.00) active on the loan ledger to enforce payment.
The Complainant categorically refuses to pay a single rupee out-of-pocket on an unexecuted credit facility where zero commercial funds were utilized (INR 0.00 principal). The Bank must execute 100% internal ledger netting to extinguish the residual INR 36,168.00 directly on the loan ledger.
"""

def generate_bank_sovereign_notice(
    account_no: str = "10265860663",
    customer_id: str = "6615598907",
    disputed_amount: str = "52,286.00",
    days_elapsed: int = 84,
    current_date: str = "23-November-2026",
) -> str:
    """Generates the Sovereign De-Escalating Administrative Notice to Bank Leadership."""
    text = f"""WITHOUT PREJUDICE — FOR SETTLEMENT PURPOSES ONLY
WITH FULL RESERVATION OF ALL STATUTORY AND LEGAL RIGHTS AND REMEDIES

Date: {current_date}

To:
1. The Office of the Managing Director & CEO (ceo@idfcfirstbank.com)
2. The Principal Nodal Officer (pno@idfcfirstbank.com)
3. The Company Secretary & Compliance Officer (secretarial@idfcfirstbank.com)
IDFC FIRST Bank Limited, Corporate Office, Mumbai

Subject: Administrative Requisition for Zero-Balance Ledger Closure, No Dues Certificate & Credit Bureau Confirmation Pursuant to Conciliation Proceedings (A/c {account_no} | Ref: SR 1165870943, SR 1169636017 & Case # 1173271260)

Respected Executive Leadership & Principal Nodal Officer,

We write to respectfully place on record a formal administrative requisition for the ledger netting and zero-balance closure of Dropline Overdraft Account No. {account_no} (Customer ID: {customer_id}), following the statutory conciliation framework established under Clause 14(8)(e) by the Office of the RBI Ombudsman.

The Complainant places the following objective, contemporaneous documentary facts before the executive leadership to facilitate an amicable and harmonious administrative closure:

1. Absence of Enforceable Contract (Section 10 of the Indian Contract Act, 1872):
Pursuant to Section 10 of the Indian Contract Act, 1872, the sanction terms table (Page 11) reflects total absence of borrower execution, rendering the credit facility inoperative ab initio due to lack of consensus ad idem. The unexecuted facility was never commercially utilized by the borrower.

2. Contemporaneous Evidentiary Record & Written Admissions of Forced Target Drawdown:
The Complainant places the incontrovertible primary evidence directly on record, proving that the credit facility was never commercially utilized and the transaction was executed solely under staff pressure to meet internal branch sales quotas:
a) Written Directive from RM Vishnu Singh (27-Jan-2026):
   Relationship Manager Mr. Vishnu Singh (vishnu.singh1@idfcfirstbank.com) issued a mandatory written directive: "NOTE—NEED TO BE FULL UTILIZATION ON 31st JAN 26" to fulfill internal month-end quotas.
b) Contemporaneous Month-End WhatsApp Pleadings from Branch Executive Shubham (31-Jan-2026):
   Branch Executive Mr. Shubham repeatedly pleaded via WhatsApp at month-end closing hours: "Sir pls Amount ko current account me transfer kar dijiye sirf aaj ke liye.... Please Sir utilised ho jayegaa". The borrower had zero commercial requirement for funds.
c) Senior Grievance Manager Ms. Girija Dure Official Admission (SR 1165870943, 21-Sep-2026):
   Senior Grievance Manager Ms. Girija Dure placed the truth squarely on the Bank's official record: "the full utilization on 31 January 2026 was done as per branch instructions, with the funds being drawn and returned within 24 hours as instructed."
d) Corroborating Bank Statements (A/c 10265860663):
   Net commercial funds deployed or utilized across the facility tenure are strictly INR 0.00. The funds were drawn on 31-Jan-2026 evening solely on branch pleading and returned intact within 24 hours.

{MATH_BREAKDOWN_TEXT}

4. Statutory Closure Timeline & Citizen's Charter TAT Breach:
Under standard banking norms and the Citizen's Charter, the mandatory turnaround time for facility closure is 15 business days. As of date, exactly {days_elapsed} days have elapsed since physical receipt stamped on 31-Aug-2026 (a delay exceeding 1,700% of standard TAT). Having already suffered an adverse finding and INR 10,000.00 deficiency award by the Hon'ble Ombudsman on 09-Nov-2026, the Regulated Entity's continued delay in executing ledger netting constitutes persistent deficiency of service under Section 2(11) of the Consumer Protection Act, 2019 and persistent non-compliance under Clause 15 of RB-IOS 2021.

5. Credit Information Companies Protection (CICRA 2005 & RBI Master Direction):
Pursuant to Section 21 of the Credit Information Companies (Regulation) Act, 2005 (CICRA 2005) and RBI Circular CEPD.PRD.No.S544/13.01.001/2023-24, the Regulated Entity is legally prohibited from reporting disputed, sub-judice fees as overdue, DPD, or SMA to credit bureaus (CIBIL, Experian, CRIF High Mark, Equifax). The Bank is requested to confirm that the bureau records for Customer ID {customer_id} reflect clean, zero-adverse status.

6. Amicable Administrative Resolution (The Mutual Closure Bridge):
In accordance with the conciliation framework established under Clause 14(8)(e) by the Office of the RBI Ombudsman, the Regulated Entity is respectfully requested to:
a) Execute internal ledger netting of the disputed ₹{disputed_amount} (including the residual ₹36,168.00) to reflect ₹0.00 zero-balance status on Account No. {account_no}.
b) Issue the formal No Dues Certificate (NDC/NOC).
c) Provide written certification of clean status with Credit Information Companies (CIBIL/Experian).

Completing these administrative steps within 7 business days enables a mutually compliant, clean institutional resolution without protracted regulatory proceedings under Clause 15.

EVIDENTIARY ANNEXURE INDEX (Section 63, Bharatiya Sakshya Adhiniyam, 2023):
- ANNEXURE-A1: Physical Closure Application Stamped by Prashant Vihar Branch (31-Aug-2026) [SHA-256 Certified]
- ANNEXURE-A2: Contemporaneous Admissions & WhatsApp Trail (RM Vishnu Singh Directive, Branch Executive Shubham Pleadings & SR 1165870943 Admission)
- ANNEXURE-A3: Dropline OD Unexecuted Sanction Terms (Page 11 consensus defect)
- ANNEXURE-A4: RBI Ombudsman Clause 14(8)(e) Conciliation Record (Case ID: 0009002746)

The Complainant remains fully committed to an amicable, administrative resolution in the mutual interest of consumer goodwill and regulatory adherence.

Respectfully submitted,
Vishal Tuli
Proprietor, M/s Vanquiish Nutrition India
Customer ID: {customer_id} | Dropline OD A/c: {account_no}
"""
    # Machine-enforced validation gate
    SovereignVoiceValidator.validate_draft(text, is_bank_settlement=True)
    return text


def generate_rbi_clause15_petition(
    account_no: str = "10265860663",
    customer_id: str = "6615598907",
    disputed_amount: str = "52,286.00",
    days_elapsed: int = 84,
    current_date: str = "23-November-2026",
    primary_complaint: str = "RB-IOS-N202627014022399",
    primary_cms_case: str = "0009002746",
    secondary_complaint: str = "N202627014025914",
) -> str:
    """Generates the Statutory Clause 15 Petition directly addressed to crpc@rbi.org.in."""
    text = f"""WITHOUT PREJUDICE — WITH RESERVATION OF ALL STATUTORY RIGHTS AND REMEDIES
Date: {current_date}

To:
The Centralised Receipt and Processing Centre (CRPC) (crpc@rbi.org.in)
The Office of the RBI Ombudsman
Reserve Bank of India

Subject: Formal Evidentiary Representation under Clause 15 — Implementation of Clause 14(8)(e) Conciliated Settlement by IDFC FIRST Bank Limited (Complaints: {primary_complaint} & {secondary_complaint} | Case ID: {primary_cms_case} | A/c {account_no})

Respected RBI Ombudsman & CRPC Authorities,

The Complainant respectfully submits this formal evidentiary representation concerning the implementation of the conciliated settlement reached under Clause 14(8)(e) on 09-Nov-2026 regarding Dropline Overdraft Account No. {account_no} (Customer ID: {customer_id}) maintained with IDFC FIRST Bank Limited.

1. Clarification Regarding Regulatory Jurisdiction (Clause 15 vs Clause 10(1)(i)):
The Complainant respectfully clarifies that this representation does not constitute a repetitive complaint under Clause 10(1)(i). The prior complaint ({primary_complaint} / Case ID: {primary_cms_case}) was disposed on 09-Nov-2026 pursuant to summary conciliation under Clause 14(8)(e). Where a Regulated Entity subsequently fails to complete the administrative ledger netting agreed under conciliation, such non-implementation falls squarely within the administrative scope of Clause 15 of the Reserve Bank - Integrated Ombudsman Scheme.

{MATH_BREAKDOWN_TEXT}

2. Contemporaneous Evidentiary Record & Bank Written Admissions:
a) Absence of Enforceable Contract: Pursuant to Section 10 of the Indian Contract Act, 1872, the sanction terms table (Page 11) reflects total absence of borrower execution, rendering the facility inoperative ab initio.
b) Written Directive from RM Vishnu Singh (27-Jan-2026): Relationship Manager Mr. Vishnu Singh (vishnu.singh1@idfcfirstbank.com) issued an explicit written directive commanding mandatory month-end drawdown: "NOTE—NEED TO BE FULL UTILIZATION ON 31st JAN 26" solely for internal branch targets.
c) Month-End WhatsApp Pleadings from Branch Executive Shubham (31-Jan-2026): Branch Executive Mr. Shubham repeatedly pleaded via WhatsApp: "Sir pls Amount ko current account me transfer kar dijiye sirf aaj ke liye.... Please Sir utilised ho jayegaa" (Borrower had zero commercial need).
d) Senior Grievance Manager Official Concession (SR 1165870943 & SR 1169636017): Ms. Girija Dure confirmed on record: "the full utilization on 31 January 2026 was done as per branch instructions, with the funds being drawn and returned within 24 hours as instructed."
e) Zero Commercial Capital Utilization: Net commercial funds deployed or utilized across the facility tenure are strictly INR 0.00.
f) Citizen's Charter TAT Breach: Under standard banking norms and the Citizen's Charter, the mandatory turnaround time for facility closure is 15 business days. As of date, exactly {days_elapsed} days have elapsed since physical receipt stamped on 31-Aug-2026 (a delay exceeding 1,700% of standard TAT). Having already suffered an adverse finding and INR 10,000.00 deficiency award by the Hon'ble Ombudsman on 09-Nov-2026, the Regulated Entity's continued delay in executing ledger netting constitutes persistent deficiency of service under Section 2(11) of the Consumer Protection Act, 2019 and persistent non-compliance under Clause 15 of RB-IOS 2021.
g) Credit Information Companies Protection: Under CICRA 2005, the bank is barred from submitting disputed balances to CIBIL / Experian.

3. Respectful Prayer to the Ombudsman:
The Complainant respectfully prays that the Office of the RBI Ombudsman:
a) Direct the Regulated Entity to complete internal ledger netting of the disputed ₹{disputed_amount} (including the residual ₹36,168.00) to achieve ₹0.00 zero-balance status on A/c {account_no}.
b) Direct the issuance of the statutory No Dues Certificate (NDC/NOC).
c) Direct verification that no adverse remarks have been reported to Credit Information Companies (CIBIL).
d) Ensure final administrative reporting under Clause 15 to bring this conciliated matter to a compliant closure.

EVIDENTIARY ANNEXURE INDEX (Section 63, Bharatiya Sakshya Adhiniyam, 2023):
- ANNEXURE-A1: Stamped Physical Closure Application (Prashant Vihar Branch, 31-Aug-2026)
- ANNEXURE-A2: Contemporaneous Evidence Trail (RM Directive, WhatsApp Pleadings & SR 1165870943 Admission)
- ANNEXURE-A3: RBI Conciliation Disposal Order under Clause 14(8)(e) (Case ID: 0009002746)

Respectfully submitted,
Vishal Tuli
Proprietor, M/s Vanquiish Nutrition India
Customer ID: {customer_id} | Dropline OD A/c: {account_no}
"""
    # Machine-enforced validation gate
    SovereignVoiceValidator.validate_draft(text, is_bank_settlement=True)
    return text
