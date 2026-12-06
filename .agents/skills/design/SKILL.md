---
name: design
description: Brutal Grug Truth architecture and feature design skill. Enforces 7 mandatory SRE design blocks before any code is written and updates g3doc runbooks upon explicit approval.
---

# `/design` — Brutal Grug Truth Feature Design

## Mode Mandate
- **Zero Yes-Man:** Challenge flawed assumptions immediately; reject speculative complexity.
- **Fail-Closed:** Expose data-corruption, retry-storm, boundary-leak, and cost risks upfront.

## Mandatory 7-Section SRE Design Contract
1. **Top 3 Adversarial Failure Modes & Blind Spots** (blast radius + deterministic mitigation)
2. **ASCII Data-Flow & State Diagram** (ingress, validation, atomic persistence, rollback)
3. **Data/Wire Schema Contract** (Protobuf/Pydantic V2/`Decimal`, backward-compatible under `CheckSchemaWireBreaking`)
4. **Idempotency & Concurrency Lock** (SHA-256 `dedup_key`, `FileLock`, atomic `tempfile + fsync + os.replace`, `BUILD.bazel` visibility)
5. **SLO / Latency / Cost Budget** (`slo.json` p95/p99 + `production/session_cost.py` `Decimal` & `compute_mol` caps)
6. **Rollout Flag & Kill-Switch** (`production/progressive_rollout.py` `1%->5%->25%->100%` + `rollback_controller.py`)
7. **Unit & Chaos Test Matrix** (`pytest -v -q --disable-socket` happy/negative/poison-pill/Exit 1-2 assertions)

## Runbook Commit Gate (After Explicit Approval)
1. Update `g3doc/<service>_master_runbook_sre_architecture.md` (or `g3doc/control_plane_master_runbook_sre_architecture.md`).
2. Verify zero drift:
```bash
python3 PRESUBMIT.py
```
