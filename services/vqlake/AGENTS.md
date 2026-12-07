# 🏛️ VQLAKE FINANCIAL LEDGER & RECONCILIATION CONSTITUTION (`//services/vqlake`)
> **Owner:** Forward Deployed Engineer (FDE) · Big Tech SRE Standard  
> **Package:** `//services/vqlake`  
> **Rule:** Zero Float Money Math. 100% Integer Paisa & Double-Entry Proof.

> 💡 **ELI10 Concept:**
> Jaise dukaan ka pakka khata-bahi har ek rupaye aur paise ko bina dashamlav (`float`) ki galti ke likhta hai aur **Debit == Credit** barabar rakhta hai—waise hi `//services/vqlake` har order, invoice, aur bank entry ko exact integer paisa me lock karta hai.

---

## 1. Core Architectural Invariants

1. **Integer Paisa Arithmetic (`1 INR = 100 paisa`):**
   - Har monetary column aur field `amount_paisa INTEGER NOT NULL CHECK(amount_paisa > 0)` par chalega.
   - Floating point (`float`) money arithmetic strictly BANNED hai taaki rounding drift zero rahe.
2. **Double-Entry Balance (`sum(debits) == sum(credits)`):**
   - Har journal transaction commit hone se pehle strict invariant validate karta hai: `sum(debits) == sum(credits)`.
   - Ek paise ka bhi imbalance hone par transaction hard-reject (`ValueError` / rollback) hoga.
3. **Transactional Outbox & DLQ:**
   - Ledger writes ke saath atomic `outbox_events` (`PENDING`, `PUBLISHED`, `DLQ`) row likhi jati hai.
   - Poison-pill events retry threshold ke baad `DLQ` (Dead-Letter Queue) me isolate hote hain taaki main pipeline block na ho.
4. **SQLite WAL + Single-Writer Lock (`base.locks.FileLock`):**
   - Sabhi SQLite databases `PRAGMA journal_mode = WAL;` aur `PRAGMA foreign_keys = ON;` enforce karte hain.
   - Concurrent writes `base.locks.FileLock` / POSIX `fcntl.flock` single-writer lock ke andar hi execute honge.
5. **Zoho Books Invoice Reconciliation:**
   - WhatsApp order SSOT records, SKU/pincode resolution, aur bank transactions Zoho Books tax invoices ke saath integer paisa precision par reconcile honge.
6. **Live Ops Daemons:**
   - Production launchd daemons: `com.fde.vqlake.whatsapp_sync` + `com.fde.vqlake.cod_dashboard`.
7. **Hermetic Testing (`--disable-socket`):**
   - Sabhi unit tests (`vqlake_test.py`, `ssot_store_test.py`, `duckdb_reconciler_test.py`, `vision_ocr_test.py`, `zoho_invoice_engine_test.py`, `whatsapp_daemon_test.py`, `held_healer_test.py`) offline `--disable-socket` par Exit Code `0` dene chahiye.
8. **Deterministic Cost Receipt (`tools/cost_receipt.py`):**
   - Har `//services/vqlake` agent task aur daemon run ke end par `cost_receipt` (`latest_session_cost_receipt`) emit aur verify hona compulsory hai.
