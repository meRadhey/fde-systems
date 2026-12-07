# Archetype Onboarding & Initialization Workflow (/archetype-init)

> **Specification:** Google SRE Canonical Archetype Scaffolder  
> **Repository:** `$HOME/Projects/FDE-Systems`  

---

## 1. Step 1: Archetype Classification (Phase 0 Sniper Lock)
Before creating or modifying a service, verify or classify its canonical archetype:
```bash
python3 -m production.service_pillar_auditor --service <service_name> --classify-only
```
- **Exit Code 0**: Emits canonical archetype (`ARCHETYPE_A_DATA_FUNNEL`, `ARCHETYPE_B_SIGNAL_PATTERN_ENGINE`, `ARCHETYPE_C_TRANSACTIONAL_CORE`, `ARCHETYPE_D_AGENTIC_WORKFLOW`, `ARCHETYPE_E_3D_WEB_ASSET_PIPELINE`).
- **Exit Code 2**: `UNKNOWN_ARCHETYPE` (missing or ambiguous `slo.json` / `CONTEXT.md`).

## 2. Step 2: 1-Shot Atomic Onboarding
Atomically scaffold a new canonical service with complete governance parity and private visibility:
```bash
bin/piper service init <service_name> --archetype <ARCHETYPE_A..E>
```

This creates all 9 canonical files:
1. `BUILD.bazel` with `package(default_visibility = ["//visibility:private"])`
2. `OWNERS` (`set noparent`)
3. `AGENTS.md` (System constitution)
4. `GEMINI.md` (Cognitive contract)
5. `slo.json` (SLO thresholds and canonical `archetype` tag)
6. `CONTEXT.md` (Domain context and archetype)
7. `__init__.py`
8. `<name>.py` (Traced entrypoint)
9. `<name>_test.py` (Hermetic unit test)

## 3. Step 3: Presubmit Verification
Run the presubmit gate to certify hermetic compliance:
```bash
python3 -m production.gate_runner
```
