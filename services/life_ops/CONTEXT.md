# LifeOps Personal & Enterprise Operations Context Record
> **Package:** `//services/life_ops`  
> **Status:** AUDITED / PRODUCTION BASELINE  
> **Archetype:** Archetype B: Signal/Pattern Engine  
> **Rule:** Strict Pydantic V2 Schemas. Calendar-Grounded Escalation FSM.

---

## 1. Domain & Scope
`//services/life_ops` automates critical personal and business operational deadlines:
- **Vehicle & Car Insurance**: Policy renewal countdowns, IDV values, and premium payments.
- **Medical & Health Insurance**: Claim documentation, coverage continuity, and T-30 alerts.
- **Statutory Bills**: Zero late-fee tracking for utilities, taxes, and credit facilities.
- **Important Communications**: Contract notices and regulatory filing deadlines.

---

## 2. Invariants & Guardrails
- Archetype Classification: `Archetype B: Signal/Pattern Engine`.
- Items validated via `models.py` Pydantic V2 schemas.
- Escalation states strictly calendar-grounded: `>30d` (PENDING), `16..30d` (NOTIFIED T-30), `8..15d` (URGENT T-15), `1..7d` (CRITICAL T-7), `<=0d` (EXPIRED).
- Single-writer mutations protected by `base.locks.FileLock`.
- Hermetic unit tests run offline with `--disable-socket`.
