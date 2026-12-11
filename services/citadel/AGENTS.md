# CITADEL EXECUTIVE COMMAND CENTRE CONSTITUTION (`//services/citadel`)

> **Package:** `//services/citadel`  
> **Role:** Read-Only Chief of Staff (CoS) Command Centre & Iron Triangle Aggregator.

## 1. Single-Writer & Read-Only Invariant
- `//services/citadel` MUST NEVER write to any other service's database (`vqlake`, `botmart`, `portfolio`, `idfc_dispute`, `life_ops`).
- All cross-service SQLite reads MUST use `?mode=ro` URI.
- Persistent memory reads/writes route strictly through `base/memory_bank.py`.
- Zero `float` arithmetic; all currency/economics use `int` paisa or `decimal.Decimal`.
- Every `//services/citadel` agent task and daemon run MUST emit and verify `cost_receipt` (`latest_session_cost_receipt`).
