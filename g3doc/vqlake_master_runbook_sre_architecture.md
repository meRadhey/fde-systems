# 🏛️ Vqlake: Master SRE Architecture & Control-Plane Runbook

> **Package:** `//services/vqlake`  
> **Archetype:** `B: Signal/Pattern Engine`  
> **Classification:** Tier-1 Operational Domain Subsystem (B: Signal/Pattern Engine)  
> **Authority:** Google SRE Standard & Monorepo Deterministic Invariant Contract

---

<!-- NOTEBOOK_DRIVE_SYNC_START -->
> **Live Master SHA:** `6274326`  
> **Synced At:** `2026-12-12 19:25:10 IST` (`2026-12-12T13:55:10Z`)  
> **Archetype:** `B: Signal/Pattern Engine`  
> **SLO Version:** `1.0.0`  
> **Runbook SHA-256:** `57e856d853e2cbb6e5420dadf6b512c24bd3e319400d55c0b208851a679738e1`  
> **Google Drive Mirror:** `$HOME/Library/CloudStorage/GoogleDrive-tuli@vanquishnutrition.com/My Drive/FDE-Systems/vqlake/vqlake_master_runbook_sre_architecture.md`
<!-- NOTEBOOK_DRIVE_SYNC_END -->

## 1. Subsystem Overview & Core Mission
`//services/vqlake` provides mission-critical operational capabilities for FDE-Systems:
- **Financial Ledger Engine:** High-speed double-entry bookkeeping with strict balance equality (`sum(debit) == sum(credit)` in integer paisa).
- **SQLite SSOT Store:** Single source of truth under POSIX file lock (`fcntl.flock`), `PRAGMA journal_mode = WAL`, and strict foreign key integrity (`PRAGMA foreign_keys = ON`).
- **Apple Silicon Vision OCR:** Sub-millisecond UPI payment slip reading on neural hardware engine with 12-digit UTR extraction and zero LLM runtime latency.
- **Atomic UTR Replay Lock & Claim (`claim_bank_transaction`):** Eliminates payment fraud (`OCR-FRAUD-01`) by rejecting already claimed or matched UTRs (`rejection_reason="UTR_ALREADY_CLAIMED"`), logging `UTR_REPLAY_BLOCKED` cryptographic audit records, and enforcing exact-1 unambiguous matches on round-amount credits (`OCR-COLLISION-02`).
- **PII & UTR Redaction (`mask_phone`, `mask_utr`):** PII protection (Pillar 19) masking 10-digit phones (`******2872`) and 12-digit UTRs (`********5432`) in Slack messages, terminal logs, and audit trails.
- **DuckDB Relational Reconciler (`duckdb_reconciler.py`):** Two-phase OLAP reconciler joining WhatsApp orders and bank transactions with idempotent `(order_id, transaction_id)` replay guards (`ssot_store.py` `reconciliation_log` & `cod_remittance_log`), courier-scored COD remittance settlement (`total_amount_paisa - advance_amount_paisa`), and batch-deduplicated `reconcile_zoho_invoices` audit.
- **Zoho Books Reconciler & GST Statutory Verification (`zoho_reconciler.py`):** Idempotent invoice deduplication, draft invoice generation, HSN/Place-of-Supply tax split validation enforcing Delhi (07) intra-state `CGST+SGST` vs inter-state `IGST`, SKU catalog alias resolution, 0-paisa drift enforcement, and golden fixture forensic checks (`fixtures/golden_zoho_invoices.json`).
- **Circuit Breakers (`circuit_breaker.py`):** Outbound circuit breakers (`OutboundCircuitBreaker`) guarding external Slack and Zoho endpoints with fail-closed protection, deterministic `execute_with_fallback` degradation, telemetry counters, and zero ambient socket calls during `--disable-socket` tests.
- **Schema Forensics & Quarantine (`schema_forensic_gate.py`):** Deterministic schema auditor (`--mode audit`) checking integrity, FKs, and WAL mode, plus automated orphan repair (`--mode repair-orphans`) relinking unique parent orders and quarantining unresolvable rows to `orphaned_line_items_quarantine`.
- **HELD State Persistence & Watchdog:** Autonomous resolution of HELD orders across missing SKUs, pincodes, and bank accounts.
- **Governance & Rollout Manifests:**
  - `services/vqlake/AGENTS.md` (integer paisa ledger constitution & `cost_receipt`)
  - `services/vqlake/GEMINI.md` (zero-float cognitive contract)
  - `services/vqlake/CONTEXT.md` (audited SSOT baseline)
  - `services/vqlake/slo.json` & `services/vqlake/slo_budget.py` (`services.vqlake.slo_budget.VQLakeSLOBudgetEnforcer`)
  - `services/vqlake/rollout_spec.json` (`stages: [1, 5, 25, 100]`, `max_retries: 2`, `production.progressive_rollout`)

---

## 2. SLO Targets & Error Budget Policy

| SLO Name | Metric Target | Goal | Window | Description |
| :--- | :--- | :---: | :---: | :--- |
| `double_entry_ledger_integrity` | `vqlake_double_entry_equality_ratio` | **100.0%** | 30d | 100% of journal transactions must balance: sum(debits) == sum(credits) in integer paisa. |
| `zero_float_compliance` | `vqlake_zero_float_ast_compliance` | **100.0%** | 30d | Zero floating-point arithmetic permitted in monetary pathways. |
| `zoho_invoice_reconciliation_ratio` | `vqlake_zoho_invoice_recon_ratio` | **99.9%** | 7d | 99.9% of WhatsApp SSOT orders must reconcile against Zoho Books tax invoices. |
| `utr_replay_fraud_prevention` | `vqlake_utr_replay_rejection_ratio` | **100.0%** | 30d | 100% of duplicate or replayed UTRs must fail closed with rejection reason and audit logging. |
| `sqlite_foreign_key_integrity` | `vqlake_foreign_key_violations` | **0** | Continuous | Zero orphaned child rows; enforced via PRAGMA foreign_keys = ON and quarantine gate. |

---

## 3. Invariant Gates & Governance

1. **Pillar 1 (Protobuf / Strict Pydantic V2 Schema Contract):** Strict typed data models with mathematical precision (`qty * rate == amount`).
2. **Pillar 2 (Hermetic SandboxFS & `--disable-socket`):** Zero ambient socket connectivity during unit tests.
3. **Pillar 3 (Chromium PRESUBMIT & TAP Presubmit Shield):** Every commit gated by `python3 PRESUBMIT.py` and `buildifier`.
4. **Pillar 4 (Critique OWNERS & Binary Access Control):** Governed by `//services/vqlake/OWNERS`.
5. **Pillar 5 (Hardware Byte Probe & AST Measurement):** Verification through ground-truth byte counts and exit codes.
6. **Pillar 13 (Outbound Circuit Breakers):** Fail-closed protection on Slack and Zoho Books APIs.
7. **Pillar 16 (Cryptographic Hash-Chained Audit Logging):** `AuditLogger` append-only hash chains for UTR replays, claims, and remittances.
8. **Pillar 18 (Distributed Tracing & Latency Timers):** `@traced` and `time.monotonic_ns()` timers across all core services.
9. **Pillar 19 (PII & Banking Masking):** Redaction of raw 10-digit phone numbers and 12-digit bank UTRs.

---

## 4. Operational Runbook & Verification Commands

### 4.1. Hermetic Verification Suite
```bash
# 1. Schema Forensic Gate Audit
python3 -m services.vqlake.schema_forensic_gate --mode audit

# 2. Buildifier Starlark formatting
buildifier --mode=check services/vqlake/BUILD.bazel

# 3. Hermetic Unit Test Battery (pytest --disable-socket)
pytest services/vqlake --disable-socket -v

# 4. Pillar 18/19/20 Runtime Guardrails & Monorepo Gate Runner
python3 production/runtime_guards.py --service vqlake
python3 -m production.gate_runner --service services/vqlake
```

### 4.2. On-Call Escalation & Primary Owners
```text
# OWNERS

# Single-Writer Boundary for VQLake Package
# Primary Maintainer: Forward Deployed Engineering (FDE-Systems)
# Approval required for all mutations.

set-owners:
  - fde-systems-core
  - vishaltuli
```
