# 🏛️ Portfolio: Master SRE Architecture & Control-Plane Runbook

> **Package:** `//services/portfolio`  
> **Archetype:** `C: Transactional Core`  
> **Classification:** Tier-1 Operational Domain Subsystem (C: Transactional Core)  
> **Authority:** Google SRE Standard & Monorepo Deterministic Invariant Contract

---

<!-- NOTEBOOK_DRIVE_SYNC_START -->
> **Live Master SHA:** `96cce2c`  
> **Synced At:** `2026-12-10 20:48:59 IST` (`2026-12-10T15:18:59Z`)  
> **Archetype:** `C: Transactional Core`  
> **SLO Version:** `1.0.0`  
> **Runbook SHA-256:** `d35804e782633fe401462d8aca9101fa00fff91cb23750d4b60ec27956874919`  
> **Google Drive Mirror:** `$HOME/Library/CloudStorage/GoogleDrive-tuli@vanquishnutrition.com/My Drive/FDE-Systems/portfolio/portfolio_master_runbook_sre_architecture.md`
<!-- NOTEBOOK_DRIVE_SYNC_END -->

## 1. Subsystem Overview & Core Mission
`//services/portfolio` provides mission-critical operational capabilities for FDE-Systems:

---

- **Archetype Characteristics:** Ledger consistency, bank/dispute reconciliation, and immutable audit trails.
- **Single-Writer Boundary:** Governed by POSIX file locks and hermetic isolation.
- **Hermetic Test Contract:** Tested with `--disable-socket` offline boundary.

---
## 2. SLO Targets & Error Budget Policy

| SLO Name | Metric Target | Goal | Window | Description |
| :--- | :--- | :---: | :---: | :--- |
| `double_entry_balance_ratio` | `portfolio_double_entry_equality_ratio` | **100.0%** | 30d | 100% of portfolio ledger transactions must satisfy sum(debits) == sum(credits). |
| `zero_float_ast_compliance` | `portfolio_zero_float_ast_compliance` | **100.0%** | 30d | Strict ban on float types and hardcoded 84.0 FX in valuation and tax-lot engines. |
| `tax_lot_fifo_integrity` | `portfolio_tax_lot_fifo_compliance` | **100.0%** | 30d | Tax lots must deplete in strict FIFO order without over-sell. |

---
## 3. Invariant Gates & Governance

1. **Pillar 1 (Protobuf / Schema Contract):** Strict typed data models with mathematical precision.
2. **Pillar 2 (Hermetic SandboxFS):** Zero ambient socket connectivity during unit tests.
3. **Pillar 3 (Chromium PRESUBMIT):** Every commit gated by `python3 PRESUBMIT.py` and `buildifier`.
4. **Pillar 4 (Critique OWNERS):** Governed by `//services/portfolio/OWNERS`.
5. **Pillar 5 (Hardware Byte Probe):** Verification through ground-truth byte counts and exit codes.

---
## 4. Operational Runbook & Verification Commands

### 4.1. Hermetic Verification
```bash
# Run hermetic test suite
python3 -m unittest discover -s . -p '*portfolio*_test.py' -v

# Validate buildifier Starlark formatting
buildifier --mode=check -r .
```

### 4.2. On-Call Escalation
- **Primary Owners:**
```text
# Single-Writer Boundary for Portfolio Package
# Primary Maintainer: Forward Deployed Engineering (FDE-Systems)
# Approval required for all mutations.

vishaltuli@local
vishaltuli
```
