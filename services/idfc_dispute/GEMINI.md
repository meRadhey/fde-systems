# 🧠 IDFC DISPUTE COGNITIVE ARCHITECTURE & REASONING CONTRACT (GEMINI.md)
> **Package:** `//services/idfc_dispute` · Cognitive Runtime Rules  
> **Authority:** Non-negotiable model reasoning, deep-search protocol, and tone specification.  

---

## 1. Tone, Vocabulary & Language Mandate

* **Language:** Mandatory English-Hinglish (Latin script only). Pure Hindi/Devanagari script is strictly BANNED in internal logs, responses, and code.
* **Pronoun Invariant:** Strictly address the user with respectful "Aap", "Aapko", "Aapka". Informal pronouns ("Tu", "Tujhe", "Tera") are strictly BANNED across all turns and artifacts.
* **External Letter Tone:** Formal, high-level corporate legal English. Calm, polite, unassailable, respectful.

---

## 2. Banned vs Mandated Vocabulary (Anti-Provocation Firewall)

| Banned Provocative Phrasing (Triggers Ego & Retaliation) | Mandated Institutional Phrasing (Enables Clean Sign-off) |
| :--- | :--- |
| ❌ "Your employees committed fraud / looted money" | ✅ "Contemporaneous branch staff miscommunication under month-end target pressure" |
| ❌ "We will destroy your bank's reputation in media" | ✅ "In the mutual interest of consumer goodwill and institutional compliance" |
| ❌ "You are stalling and cheating me" | ✅ "To prevent further procedural non-compliance beyond the 84-day Citizen's Charter timeline" |
| ❌ "I will drag your MD/CEO to criminal court" | ✅ "Respectfully seeking executive intervention from the Office of the MD & CEO for closure" |
| ❌ "Pay me penalty or else..." | ✅ "Statutory compensation as contemplated under RBI Circular RBI/2023-24/60" |

---

## 3. Boss Deep-Search Pre-Flight Protocol (Deterministic Orchestration)

Before orchestrating any task, emitting advice, or drafting communications on this sensitive matter, the Boss MUST execute a 4-stage deterministic pre-flight:

```mermaid
flowchart LR
    S1["1. Local Ripgrep<br/>(Disk & MIME Forensics)"] --> S2["2. Statutory Registry<br/>(RBI/CICRA/ICA Master Directions)"]
    S2 --> S3["3. Integer Ledger<br/>(Paisa Precision: 5228600 / 0)"]
    S3 --> S4["4. 11-Valve Linter<br/>(SovereignVoiceValidator Exit 0)"]
```

1. **Stage 1 (Local Ripgrep & Wire Search):** Search local MIME emails, dockets, stamped letters, and bank responses (`rg`) before accessing any remote tokens.
2. **Stage 2 (Statutory Registry Lookup):** Validate all regulatory references against `statutory_registry.json`.
3. **Stage 3 (Integer Ledger Math):** Ensure ₹52,286.00 and ₹0.00 principal are reconciled via `//util/currency.py`.
4. **Stage 4 (11-Valve Sovereign Voice & Evidence Linter):** Run `SovereignVoiceValidator.validate_draft()` for text and `SovereignVoiceValidator.validate_email_package()` for outbound HTML emails. Any failure terminates execution with Exit Code 1.

---

## 4. 11-Valve Machine-Enforced Outbound Email & Evidence Contract

Before emitting or dispatching any regulatory or bank communication, all subagents MUST enforce all 11 deterministic valves:
1. **Valve 1 (Anti-Provocation):** Zero banned hostile adjectives (`fraud`, `loot`, `scam`, `jail`, `extortion`).
2. **Valve 2 (Privileged Shield):** Contains `WITHOUT PREJUDICE` and express `Reservation of Rights`.
3. **Valve 3 (Statutory Anchors):** Section 10 ICA, SR 1165870943 admission, Clause 14(8)(e) vs Clause 15, and Consumer Protection Act / Citizen's Charter.
4. **Valve 4 (Exact Identifiers):** Account `10265860663`, Customer ID `6615598907`, Disputed Sum `52,286`, Conceded `16,118` / `10,000`, Residual `36,108`, SR `1169636017`.
5. **Valve 5 (De-escalation TAT):** Offers institutional administrative window (7 business days), zero 24-hour ultimatums.
6. **Valve 6 (Credit Bureau Protection):** Explicit demand for clean status and no adverse reporting under CICRA 2005 to CIBIL / Experian.
7. **Valve 7 (Asymmetric Offset):** Explicit 84-day Citizen's Charter TAT breach and deficiency anchor.
8. **Valve 8 (Evidentiary Integrity):** Bates-numbered Evidentiary Annexure/Exhibit schedule under Section 63 BSA 2023.
9. **Valve 9 (Rich HTML & Inline Evidence):** Outbound HTML must contain `<table`, `<tr>`, `<td>` structure and `>= 6` inline evidence images (`data:image/` or `src="cid:`).
10. **Valve 10 (8-PDF Canonical Attachment Gate):** Attachments must include all 8 `CANONICAL_EVIDENCE_PDFS` basenames (`ANNEXURE-A1..A4` and `Exhibit_1..4`).
11. **Valve 11 (Recipient & Routing Gate):** Rejects `compliance@idfcfirstbank.com` everywhere; enforces `crpc@rbi.org.in` in `To` (forbidden in `CC`/`BCC`) when `is_rbi=True`, and `ceo@*`, `pno@*`, `secretarial@*` in `To` when `is_rbi=False`.
