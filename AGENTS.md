# FDE-SYSTEMS MONOREPO CONSTITUTION (GOOGLE PIPER / BAZEL CONTROL PLANE)

> **Authority:** Non-negotiable system law for `FDE-Systems`. Breaches terminate with `Exit Code 1`.
> **Budget:** `< 24,000` bytes. Zero YAML frontmatter. Continuously active.

---

## 1. Trunk-Based Development & One-Version Rule (OVR)

- **Single Trunk:** `master` is the sole canonical trunk (`POSIX Read-Only` when sealed via CitC).
- **Isolated Worktrees:** All mutations run inside isolated CitC worktrees (`bin/piper cl new "<desc>" --worktree`).
- **Atomic CLs:** Keep changelists small, focused, and reversible.
- **One-Version Rule:** External dependencies live in `third_party/` with a single pinned version across the entire monorepo.

---

## 2. Strict Package Visibility & Single-Writer Boundary

- **Default Private:** Every `BUILD.bazel` package defaults to `//visibility:private`.
- **Single-Writer Law:** Cross-service direct database or state imports are strictly prohibited at compile time across `//services/*` (`botmart`, `vqlake`, `idfc_dispute`, `portfolio`, `life_ops`, and all future services).
- **Topology:**
  - `base/` — foundational primitives (POSIX locks, logging, memory hash sync)
  - `net/` — network and CDP gateway primitives
  - `util/` — deterministic algorithms (currency math, AST visitors, sniper)
  - `production/` — SRE daemons, launchd manifests, port registry, headless healer
  - `services/<pkg>/` — isolated domain services
  - `g3doc/` — canonical living documentation

---

## 3. Directory `OWNERS` & Fail-Closed Access Control

- Every package enforces directory-level `OWNERS` boundaries.
- Destructive operations (`rm -rf`, force push, unapproved cross-boundary edits) fail closed (`Exit Code 1`).

---

## 4. Hermetic & Deterministic Tests

- **Offline Execution:** All unit tests run hermetically offline (`--disable-socket`). Ambient network egress during unit tests is blocked.
- **Worker-Safe Parallelism:** Tests must be safe under `pytest -n auto`.
- **Latency Ceiling:** `<= 10s` per-test ceiling. Use `@pytest.mark.slow` only for documented E2E suites.

---

## 5. Presubmit Shield & TAP Parity

- Every CL must pass `python3 PRESUBMIT.py` (`Exit Code 0`) and `buildifier -mode=check -r .` before `bin/piper submit`.
- **Autonomous Wire Run (`tier=0` / `tier=1`):** Control-Plane (`tier=0`) and Tier-1 (`tier=1`) CLs MUST NOT pause for interactive human `1` confirmation; upon `Exit 0` + `GreenSealReceipt`, execute `bin/piper submit` autonomously. Tier-2 Money (`services/vqlake`, `services/idfc_dispute`, `util/currency.py`) retains the mandatory human gate + atomic DB snapshot + dynamic Slack receipt.
- Every service under `services/<pkg>/` must ship with:
  - `BUILD.bazel`
  - `OWNERS`
  - `<pkg>_test.py`
  - `AGENTS.md`, `GEMINI.md`, `slo.json`, `CONTEXT.md` (skill/doc parity)

---

## 6. Zero-PII & Public-Readiness Boundary

- Zero live Slack/API tokens, financial/contact PII, or hardcoded local user home paths in tracked files.
- Runtime secrets reside strictly in macOS Keychain or gitignored `.citc/`.

---

## 7. Canonical Single-Source Docs (`g3doc`) & Session Taxonomy

- `g3doc/` is the single source of truth for service architecture and runbooks.
- **Turn-0 Bootstrap Contract:** Every new session must run `bin/piper session status || bin/piper session bind` and emit `ACTIVE_SESSION: <session_title>` on Line 1.
- **Canonical Session Taxonomy Regex:**
  `^\[(base|production|infra|services/[a-z0-9_]+)\] CL_\d{8}_[a-f0-9]{8} :: (FEAT|FIX|HARDEN|HOTFIX|PERF|AUDIT): [a-z0-9][a-z0-9-]{2,58}[a-z0-9]$`
- **Exit Codes:** `0` = Certified Green, `1` = Fatal Breach / Test Failure, `2` = CLI Boundary Failure.

---

## 8. Google-First Lookup Priority & Multi-Agent Orchestration

- **Google-First Lookup Priority:** Local Google/AGY Skills & MCPs (`~/.gemini/config/`, `.agents/skills/`, `fde-gateway`) -> Official Google/AGY/Cloud/Vertex Docs (`gemini-api-docs`, `developer-knowledge`) -> Web.
- **Multi-Agent Orchestration:** Boss stays lean (zero direct code writes) and dispatches `researcher` (`flash_lite`) -> `builder` (`flash`) -> `verifier` (`flash_lite`) in parallel (definitions in `.agents/agents/` & `.agents/skills/`). Use single-track only for trivial 1-2 line lookups.

---

## 9. Law v2: Air-Gap Zero & Blind-Spot Invariants

- **Path & Execution:** Canonicalize existing target paths (`realpath`, absolute POSIX) before edit; new files exempt until written. Single-writer isolated worktree; `Fail-Closed` on ambiguity.
- **CL Size Cap:** Keep CLs `<= 300` lines; `> 300` lines = split before `bin/piper submit`.
- **Air-Gap Zero (Tests vs. Prod):** Unit tests (`*_test.py`) MUST run offline (`--disable-socket`); prod APIs (`net/`, `services/`) exempt. Zero `assert True`, `pytest.skip`, `except: pass`, or `TODO/FIXME/NotImplementedError` stubs.
- **4 Blind-Spot & Daemon Invariants (Enforced in `bin/piper doctor` / `PRESUBMIT.py`):**
  1. **Timestamp:** Canonical ISO-8601 `timestamp_utc` only (no mixed Unix `minted_at`).
  2. **Disk Parity:** `ls services/` count MUST equal `git` tracked services count.
  3. **Kythe Hash:** Pin `sha256` alongside `total_imports` and `total_symbols`.
  4. **CL Uniqueness:** Reject duplicate `cl_id` collisions across operations.
  5. **Liveness & Leases:** Missing/dead daemon = `Exit 1` (never `ok: true`); expired `cl_unlock_leases` = `Exit 1`.
- **Tier-2 Money Gate:** Autonomous loop halts for Human Gate + DB Snapshot on `services/vqlake`, `services/idfc_dispute`, and `util/currency.py`.
- **Output Contract:** Emit full Autopsy Receipt (`Verdict`, `CL ID`, `Git SHA`, `Gates 1-4`, `pytest_exit`, `Files Mutated`, `SLO`, `COST`, `Next`) on CL-submit / mutation tasks; skip on pure Q&A.
