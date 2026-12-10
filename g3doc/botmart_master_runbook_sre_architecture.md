# 🏛️ Botmart: Master SRE Architecture & Control-Plane Runbook

> **Package:** `//services/botmart`  
> **Archetype:** `B: Signal/Pattern Engine`  
> **Classification:** Tier-1 Operational Domain Subsystem (B: Signal/Pattern Engine)  
> **Authority:** Google SRE Standard & Monorepo Deterministic Invariant Contract

---

<!-- NOTEBOOK_DRIVE_SYNC_START -->
> **Live Master SHA:** `96cce2c`  
> **Synced At:** `2026-12-10 20:48:59 IST` (`2026-12-10T15:18:59Z`)  
> **Archetype:** `A: Data/Funnel`  
> **SLO Version:** `1.0.0`  
> **Runbook SHA-256:** `4adcb6c47e16138ca8333fa8be02c41451905e35fe79dc140e920db74d8188ae`  
> **Google Drive Mirror:** `$HOME/Library/CloudStorage/GoogleDrive-tuli@vanquishnutrition.com/My Drive/FDE-Systems/botmart/botmart_master_runbook_sre_architecture.md`
<!-- NOTEBOOK_DRIVE_SYNC_END -->

## 1. Subsystem Overview & Core Mission
`//services/botmart` provides mission-critical operational capabilities for FDE-Systems:

---

- **Archetype Characteristics:** Event-driven real-time stream analysis, SMS/chat classification, and trigger dispatch.
- **Single-Writer Boundary:** Governed by POSIX file locks and hermetic isolation.
- **Hermetic Test Contract:** Tested with `--disable-socket` offline boundary.

---
## 2. SLO Targets & Error Budget Policy

| SLO Name | Metric Target | Goal | Window | Description |
| :--- | :--- | :---: | :---: | :--- |
| `lead_schema_validation_ratio` | `botmart_pydantic_v2_validation_ratio` | **100.0%** | 30d | 100% of ingress buy-leads must pass strict Pydantic V2 model validation. |
| `sniper_freshness_sla` | `botmart_lead_freshness_under_30m_ratio` | **99.5%** | 7d | 99.5% of processed buy-leads must be within the 30-minute freshness window. |
| `intent_scoring_latency_p95` | `botmart_intent_scoring_p95_ms` | **95.0%** | 7d | 95% of intent scoring runs must complete within 200ms. |

- **Deterministic Budget Enforcer:** `services/botmart/slo_budget.py` (`services.botmart.slo_budget.SLOBudgetEnforcer`) loads `services/botmart/slo.json` and enforces zero-drift error budgets across validation, freshness, and scoring latency.
- **Dapper Trace Propagation:** `services/botmart/pipeline.py` (`services.botmart.pipeline.BotmartPipeline`) propagates `util.dapper.TraceContext` (`trace_id` & parent-child `span_id`s via `util.dapper.SpanRecorder`) across `services/botmart/buylead_filter.py` -> `services/botmart/intent_scorer.py` -> `services/botmart/lead_sink.py`.

---
## 3. Invariant Gates & Governance

1. **Pillar 1 (Protobuf / Schema Contract):** Strict typed data models with mathematical precision.
2. **Pillar 2 (Hermetic SandboxFS):** Zero ambient socket connectivity during unit tests.
3. **Pillar 3 (Chromium PRESUBMIT):** Every commit gated by `python3 PRESUBMIT.py` and `buildifier`.
4. **Pillar 4 (Critique OWNERS):** Governed by `//services/botmart/OWNERS`.
5. **Pillar 5 (Hardware Byte Probe):** Verification through ground-truth byte counts and exit codes.

---
## 4. Operational Runbook & Verification Commands

### 4.1. Hermetic Verification
```bash
# Run hermetic test suite
python3 -m unittest discover -s . -p '*botmart*_test.py' -v

# Validate buildifier Starlark formatting
buildifier --mode=check -r .
```

### 4.2. On-Call Escalation
- **Primary Owners:**
```text
OWNERS:[@vishaltuli]
per-file * = @vishaltuli
```
