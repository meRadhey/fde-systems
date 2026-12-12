# 🏛️ IdfcDispute: Master SRE Architecture & Control-Plane Runbook

> **Package:** `//services/idfc_dispute`  
> **Archetype:** `C: Transactional Core`  
> **Classification:** Tier-1 Operational Domain Subsystem (C: Transactional Core)  
> **Authority:** Google SRE Standard & Monorepo Deterministic Invariant Contract

---

<!-- NOTEBOOK_DRIVE_SYNC_START -->
> **Live Master SHA:** `6d014b0`  
> **Synced At:** `2026-12-12 19:01:39 IST` (`2026-12-12T13:31:39Z`)  
> **Archetype:** `C: Transactional Core`  
> **SLO Version:** `1.0.0`  
> **Runbook SHA-256:** `c8575628af8f793011e35f0a9843748fbf753bcc3c622e5c95f4626717fd1db1`  
> **Google Drive Mirror:** `$HOME/Library/CloudStorage/GoogleDrive-tuli@vanquishnutrition.com/My Drive/FDE-Systems/idfc_dispute/idfc_dispute_master_runbook_sre_architecture.md`
<!-- NOTEBOOK_DRIVE_SYNC_END -->

## 1. Subsystem Overview & Core Mission
`//services/idfc_dispute` provides mission-critical operational capabilities for FDE-Systems:

---

- **Archetype Characteristics:** Ledger consistency, bank/dispute reconciliation, and immutable audit trails.
- **Single-Writer Boundary:** Governed by POSIX file locks and hermetic isolation.
- **Hermetic Test Contract:** Tested with `--disable-socket` offline boundary.
- **Governance & Rollout Manifests:**
  - `services/idfc_dispute/AGENTS.md` (11-valve outbound doctrine & `cost_receipt`)
  - `services/idfc_dispute/GEMINI.md` (anti-provocation cognitive contract)
  - `services/idfc_dispute/CONTEXT.md` (immutable evidentiary baseline)
  - `services/idfc_dispute/slo.json` & `services/idfc_dispute/slo_budget.py` (`services.idfc_dispute.slo_budget.IDFCDisputeSLOBudgetEnforcer`)
  - `services/idfc_dispute/rollout_spec.json` (`stages: [1, 5, 25, 100]`, `max_retries: 2`, `production.progressive_rollout`)

---
## 2. SLO Targets & Error Budget Policy

| SLO Name | Metric Target | Goal | Window | Description |
| :--- | :--- | :---: | :---: | :--- |
| `ledger_and_lineage_integrity` | `sha256_lineage_and_hash_chain_compliance` | **100.0%** | 30d | 100% of dispute chronology records and compiled drafts must have unbroken SHA-256 hash chains and match the live lineage root. |
| `mathematical_identity_invariant` | `paise_accounting_zero_drift` | **100.0%** | 30d | Zero tolerance for mathematical drift: gross (5228600) - conceded (2611800) == residual (2616800) and net_payable == 0. |
| `forensic_gate_pass_rate` | `forensic_gate_exit_0_ratio` | **100.0%** | 7d | All 4 forensic gate valves must verify Exit 0 on presubmit and commit. |

---
## 3. Invariant Gates & Governance

1. **Pillar 1 (Protobuf / Schema Contract):** Strict typed data models with mathematical precision.
2. **Pillar 2 (Hermetic SandboxFS):** Zero ambient socket connectivity during unit tests.
3. **Pillar 3 (Chromium PRESUBMIT):** Every commit gated by `python3 PRESUBMIT.py` and `buildifier`.
4. **Pillar 4 (Critique OWNERS):** Governed by `//services/idfc_dispute/OWNERS`.
5. **Pillar 5 (Hardware Byte Probe):** Verification through ground-truth byte counts and exit codes.

---
## 4. Operational Runbook & Verification Commands

### 4.1. Hermetic Verification
```bash
# Run hermetic test suite
python3 -m unittest discover -s . -p '*idfc_dispute*_test.py' -v

# Validate buildifier Starlark formatting
buildifier --mode=check -r .
```

### 4.2. On-Call Escalation
- **Primary Owners:**
```text
# OWNERS for //services/idfc_dispute
# Governs access control and AI agent mutation constraints.

set noparent

# Primary Legal Engineering & SRE Owners (Human Architects)
alice@local
tuli@vanquishnutrition.com
sre-cold-verifier@google.com

# AI Agent Mutation Boundaries:
# Autonomous AI Agents are STRICTLY PROHIBITED from directly modifying:
#   - case_facts.json (Evidentiary facts baseline)
#   - gotchas.json (Regulatory & procedural traps)
#   - research_dossier.json (Verified RBI statutory registry)
#   - *_gate.py (Litigation & forensic gates)
# All modifications require Human Architect sign-off.
```
