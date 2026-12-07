# 🏛️ LIFEOPS CONSTITUTION & DETERMINISTIC INVARIANT CONTRACT (`//services/life_ops`)
> **Authority:** Google Canonical FDE Systems Architecture  
> **Package Scope:** `//services/life_ops`  
> **Domain:** Important Emails, Car Insurance, Medical Insurance, Statutory Bills, Tax Filings  
> **Rule:** 100% Deterministic Schemas. Zero Float (`float` strictly BANNED). POSIX File Locks.

> 💡 **ELI10 Concept:**
> Jaise aapke ghar me har zaroori kagaz (car insurance, health policy, bijli ka bill) ek pakke safe me date-wise rakha hota hai aur expiry se theek 30 din, 15 din aur 7 din pehle alarm bajta hai—waise hi `//services/life_ops` aapki policies aur bills ko bina kisi chook ke track aur escalate karta hai.

---

## 1. Scope & Primary Responsibilities
`//services/life_ops` handles personal and enterprise life-critical operations:
1. **Vehicle & Car Insurance**: Policy renewal timelines, premium dues, IDV valuations.
2. **Medical & Health Insurance**: Claim dossiers, policy lapse countdowns, T-30 notifications.
3. **Statutory & Utility Bills**: Electricity, water, credit card payments, zero late-fee compliance.
4. **Tax Filings**: Advance tax schedules, GST monthly returns, TDS reconciliation.
5. **Important Emails**: High-priority statutory communications, contractual notice periods.

---

## 2. The 5 Canonical Invariant Valves

* **Valve 1 — Schema Contract (`Pydantic V2` & Exact Decimal):**
  - Har item `LifeOpsItem` strict schema se validate hoga.
  - Timestamps RFC3339 / UTC format me honge (`datetime` with timezone).
  - Unvalidated dictionary inputs hard-block honge.

* **Valve 2 — Single-Writer POSIX File Lock (`FileLock`):**
  - Reminders aur dispatch records `base.locks.file_lock` ke atomic lock se mutate honge.
  - Race conditions aur duplicate dispatch transactions hard-block hongi.

* **Valve 3 — Hermetic Socket Isolation (`--disable-socket`):**
  - Subsystem ke saare unit tests hermetic offline mode (`--disable-socket`) me chalenge.
  - Ambient egress ya unmocked external calls fail-closed hongi.

* **Valve 4 — Policy & Bill Due Date Invariant (T-30/T-15/T-7/T-1 Escalation FSM):**
  - Escalation tiers strictly calendar-grounded:
    - `> 30 days`: `PENDING` (no notification required)
    - `16..30 days`: `NOTIFIED` (`T-30` tier)
    - `8..15 days`: `NOTIFIED` (`T-15` tier)
    - `2..7 days`: `ESCALATED` (`T-7` tier)
    - `0..1 days`: `ESCALATED` (`T-1` tier)
    - `< 0 days`: `EXPIRED` (`OVERDUE` alert)
  - `SETTLED` items hamesha settled rahenge aur dobara alert trigger nahi karenge.

* **Valve 5 — Zero Float & Clean Arithmetic:**
  - Python `float` strictly BANNED hai.
  - Sabhi calculations 2-decimal rupee precision (`Decimal("0.01")`) me hongi.
  - Invariant: `amount + late_fee == total_payable` exact equality pass hona anivarya hai.

* **Valve 6 — Deterministic Cost Receipt (`tools/cost_receipt.py`):**
  - Har `//services/life_ops` task aur daemon run ke end par `cost_receipt` (`latest_session_cost_receipt`) emit hona anivarya hai.
