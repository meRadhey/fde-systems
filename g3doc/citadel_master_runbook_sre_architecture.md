<!-- NOTEBOOK_DRIVE_SYNC_START -->
> **Live Master SHA:** `62e10e6`  
> **Synced At:** `2026-12-12 18:58:23 IST` (`2026-12-12T13:28:23Z`)  
> **Archetype:** `B: Signal/Pattern Engine`  
> **SLO Version:** `1.0.0`  
> **Runbook SHA-256:** `f1ba5e03f6b9ceff5451470213c11c1d4471ee818758ee0ecf399d754e6fce61`  
> **Google Drive Mirror:** `$HOME/Library/CloudStorage/GoogleDrive-tuli@vanquishnutrition.com/My Drive/FDE-Systems/citadel/citadel_master_runbook_sre_architecture.md`
<!-- NOTEBOOK_DRIVE_SYNC_END -->

# Citadel Master Runbook & SRE Architecture (`//services/citadel`)

> **Package:** `//services/citadel`  
> **Archetype:** `B: Signal/Pattern Engine`  
> **Classification:** Tier-0 Executive Command Centre (`tier-0-executive`)  
> **Authority:** Google SRE Standard & Monorepo Deterministic Invariant Contract

---

## 1. Subsystem Overview & Core Mission
- **Package:** `//services/citadel`
- **Role:** Read-Only Chief of Staff Command Centre (Iron Triangle: SRE + DORA + FinOps).
- **Memory:** `base/memory_bank.py` (SQLite WAL + FTS5).
- **Sentinel:** `net/slack_master.py` + `net/slack_socket_listener.py`.
- **Pipeline Modules:** `services/citadel/aggregator.py` + `services/citadel/digest.py`.
- **Governance & Rollout Manifests:**
  - `services/citadel/AGENTS.md` (read-only `?mode=ro` invariant & `cost_receipt`)
  - `services/citadel/GEMINI.md` (Iron Triangle runtime contract)
  - `services/citadel/CONTEXT.md` (executive command centre baseline)
  - `services/citadel/slo.json` & `services/citadel/slo_budget.py` (`services.citadel.slo_budget.CitadelSLOBudgetEnforcer`)
  - `services/citadel/rollout_spec.json` (`stages: [1, 5, 25, 100]`, `max_retries: 2`, `production.progressive_rollout`)

---

## 2. SLO Targets & Error Budget Policy

| SLO Name | Metric Target | Goal / Threshold | Window | Description |
| :--- | :--- | :---: | :---: | :--- |
| `citadel_readonly_uri_compliance` | `citadel_readonly_uri_compliance_ratio` | **100.0% (`1.0`)** | 30d | All cross-service SQLite reads must enforce `?mode=ro` URI isolation. |
| `citadel_digest_latency_p95_ms` | `citadel_digest_latency_p95_ms` | **<= 250.0ms (95.0%)** | 30d | 95th percentile executive digest aggregation must complete within 250ms. |

- **Deterministic Budget Enforcer:** `services/citadel/slo_budget.py` (`services.citadel.slo_budget.CitadelSLOBudgetEnforcer`) loads `services/citadel/slo.json` via `base.slo_budget.load_slo_spec` and enforces read-only URI and digest latency budgets.

---

## 3. Invariant Gates & Governance
1. **Read-Only Isolation:** Zero writes to external service databases (`vqlake`, `botmart`, `portfolio`, `idfc_dispute`, `life_ops`).
2. **Hermetic SandboxFS:** Zero ambient socket egress during unit tests (`--disable-socket`).
3. **Critique OWNERS:** Governed by `//services/citadel/OWNERS` (`services/citadel/OWNERS`).

---

## 4. Operational Runbook & Verification Commands

### 4.1. Hermetic Verification
```bash
# Run hermetic test suite
pytest services/citadel/citadel_test.py --disable-socket -v

# Progressive rollout canary gate (1% -> 5% -> 25% -> 100%)
python3 -m production.progressive_rollout --spec services/citadel/rollout_spec.json

# Validate buildifier Starlark formatting
buildifier -mode=check services/citadel/BUILD.bazel
```
