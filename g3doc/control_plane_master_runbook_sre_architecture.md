# 🏛️ Control Plane: Master SRE Architecture & Control-Plane Runbook

> **Package:** `//production`  
> **Archetype:** `Piper Control Plane & Multi-Service Orchestrator`  
> **Classification:** Universal Control-Plane & Daemon Invariant Subsystem  
> **Authority:** Google SRE Standard & Monorepo Deterministic Invariant Contract

---

<!-- NOTEBOOK_DRIVE_SYNC_START -->
> **Live Master SHA:** `6274326`  
> **Synced At:** `2026-12-12 19:25:10 IST` (`2026-12-12T13:55:10Z`)  
> **Archetype:** `Piper Control Plane & Multi-Service Orchestrator`  
> **SLO Version:** `1.0.0`  
> **Runbook SHA-256:** `0a526c2c17e11539d9c14681c3f61720448e810c4cf7fed67b455eaa16b169c0`  
> **Google Drive Mirror:** `$HOME/Library/CloudStorage/GoogleDrive-tuli@vanquishnutrition.com/My Drive/FDE-Systems/control_plane/control_plane_master_runbook_sre_architecture.md`
<!-- NOTEBOOK_DRIVE_SYNC_END -->

## 1. Subsystem Overview & Core Mission
`//production` provides mission-critical operational capabilities for FDE-Systems:

Core SRE Monorepo Control Plane governing bin/piper, base/, production/, tools/, and PRESUBMIT.py.

- **Archetype Characteristics:** Universal monorepo orchestration, SRE invariants, presubmit gates, and canary rollouts.
- **Single-Writer Boundary:** Governed by POSIX file locks and hermetic isolation.
- **Hermetic Test Contract:** Tested with `--disable-socket` offline boundary.

---
## 2. SLO Targets & Error Budget Policy

| SLO Name | Metric Target | Goal | Window | Description |
| :--- | :--- | :---: | :---: | :--- |
| `presubmit_pipeline_integrity` | `presubmit_pass_ratio` | **99.9%** | 30d | Presubmit and hermetic test pipeline pass ratio. |
| `hermetic_test_latency` | `tap_latency_p95_ms` | **95.0%** | 7d | 95th percentile TAP hermetic execution must finish under 3000ms. |
| `zero_drift_policy` | `drift_zero_breach_ratio` | **100.0%** | 30d | Zero unauthorized drift across all monorepo invariants. |

---
## 3. Invariant Gates & Governance

1. **Pillar 1 (Protobuf / Schema Contract):** Strict typed data models with mathematical precision.
2. **Pillar 2 (Hermetic SandboxFS):** Zero ambient socket connectivity during unit tests.
3. **Pillar 3 (Chromium PRESUBMIT):** Every commit gated by `python3 PRESUBMIT.py` and `buildifier`.
4. **Pillar 4 (Critique OWNERS):** Governed by `//production/OWNERS`.
5. **Pillar 5 (Hardware Byte Probe):** Verification through ground-truth byte counts and exit codes.

---
## 4. Operational Runbook & Verification Commands

### 4.1. Hermetic Verification
```bash
# Run hermetic test suite
python3 -m unittest discover -s . -p '*control_plane*_test.py' -v

# Validate cross-service rollout_spec / slo.json / AGENTS.md / GEMINI.md / g3doc parity
python3 scripts/validate_cross_service_parity.py --json
pytest tests/cross_service_g3doc_parity_test.py --disable-socket -v

# Validate buildifier Starlark formatting
buildifier -mode=check -r .
```

### 4.2. On-Call Escalation
- **Primary Owners:**
```text
set noparent
vishaltuli@local

# Per-file granular rules
per-file *.bazel=vishaltuli@local
per-file MODULE.bazel=vishaltuli@local
per-file .bazelrc=vishaltuli@local
per-file PRESUBMIT.py=vishaltuli@local
```
