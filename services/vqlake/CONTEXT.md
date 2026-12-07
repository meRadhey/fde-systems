# VQLake Financial Ledger & Reconciliation Context Record
> **Package:** `//services/vqlake`  
> **Status:** AUDITED / PRODUCTION BASELINE  
> **Rule:** Integer Paisa Arithmetic (`1 INR = 100 paisa`). Zero Float.

---

## 1. Domain & Scope
`//services/vqlake` is the financial core and SSOT ledger for commercial trade operations:
- **WhatsApp Order Ingress**: Captured via AppleScript / Chrome DOM into SQLite SSOT store (`ssot_store.py`).
- **Zoho Books Invoice Engine**: Tax invoice generation, GST splitting (CGST/SGST/IGST), and invoice auditing (`zoho_invoice_engine.py`, `zoho_invoice_auditor.py`).
- **DuckDB Bank Reconciliation**: Automated reconciliation between bank statement feeds and Zoho Books ledgers (`duckdb_reconciler.py`).
- **Vision OCR Slip Processing**: Extract logistics dispatch slips with hermetic verification (`vision_ocr.py`).

---

## 2. Invariants & Guardrails
- All monetary fields are typed as `amount_paisa INTEGER NOT NULL CHECK(amount_paisa > 0)`.
- Float conversions (`float()`) are strictly blocked at compile time and ast presubmit.
- Single-writer writes guarded by `base.locks.FileLock` on SQLite WAL databases.
- Hermetic unit tests run offline with `--disable-socket`.
