# 🏛️ FDE-Systems g3doc: Monorepo Living System Handbook

> **Reference Standard:** Google `//google3/g3doc` Internal Documentation System  
> **Status:** ACTIVE & LIVING  
> **Scope:** Clean, non-bloated, single-source-of-truth system documentation.

---

## 1. Monorepo Principles
1. **AI is Probabilistic. Business, Ledger & State are 100% Deterministic.**
2. **Pehle Naapa, Phir Bola:** Every assertion requires raw byte proof or deterministic exit codes.
3. **Hermetic Isolation:** All builds and tests execute hermetically offline.
4. **Google Canonical Interface:** Every directory implements `BUILD.bazel` + `OWNERS` + `PRESUBMIT.py`.

---

## 2. Directory Layout & Package Roles

| Canonical Package | Role & Invariants |
| :--- | :--- |
| `//base` | Foundational primitives: memory sync, POSIX file locks, logging |
| `//net` | CDP WebSocket client, HTTP fetch, Port 9222 gateway |
| `//util` | Currency math sanitizer, string parsers, AST visitors |
| `//production` | Launchd plists, port manifests, SRE daemons |
| `//third_party` | Pinned Python wheels under strict Single-Version Rule |
| `//g3doc` | Clean markdown documentation ([piper_architecture.md](piper_architecture.md), [piper_architecture.png](piper_architecture.png), [vqlake_master_runbook_sre_architecture.md](vqlake_master_runbook_sre_architecture.md), [portfolio_master_runbook_sre_architecture.md](portfolio_master_runbook_sre_architecture.md), [idfc_dispute_master_runbook_sre_architecture.md](idfc_dispute_master_runbook_sre_architecture.md), [botmart_master_runbook_sre_architecture.md](botmart_master_runbook_sre_architecture.md), [control_plane_master_runbook_sre_architecture.md](control_plane_master_runbook_sre_architecture.md), [life_ops_master_runbook_sre_architecture.md](life_ops_master_runbook_sre_architecture.md), [citadel_master_runbook_sre_architecture.md](citadel_master_runbook_sre_architecture.md)) |
| `//services/...` | Canonical ingested services (`botmart`, `vqlake`, `idfc_dispute`, `portfolio`, `life_ops`, `citadel`) |

---

## 3. Presubmit Gates & DoD
- Run `python3 PRESUBMIT.py` to assert buildifier formatting and hermetic pytest pass.
- All commits require clean git working tree and `Exit Code: 0`.
