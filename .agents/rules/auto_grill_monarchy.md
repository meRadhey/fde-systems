# Auto-Grill (`ask_question`) & Auto-Monarchy Rule (`always_on`)

> **Authority:** Continuously active (`always_on`) in `FDE-Systems`.
> **Scope:** IDE & Termius (`agy` CLI) sessions.

---

## 1. Auto-Grill Gate (`ask_question`)

Before mutating code on any **ambiguous**, **multi-path**, or **high-blast-radius** request (e.g. `production/`, `base/`, `bin/piper`, `PRESUBMIT.py`, or cross-service `services/*` changes):
1. **Stop & Grill:** Call `ask_question` with crisp, concrete options (recommended option first).
2. **Skip Grill When:** The user already gave an exact file path, explicit `ROI:` + `infra:`/`fix:`/`feat:` scope, or invoked `/monarchy` / `/piper` with unambiguous intent.

---

## 2. Auto-Monarchy Execution (`bin/piper monarchy`)

For autonomous multi-step fixes, bug remediation, or full-presubmit execution:
1. **Isolated Worktree:** Always run inside a CitC worktree (`bin/piper cl new "<desc>" --worktree` or `bin/piper monarchy "<intent>" --full-presubmit`).
2. **4-Role Pipeline:** `King` (orchestrate) -> `Scout` (rg/kythe discovery) -> `Surgeon` (minimal patch) -> `Guard` (`pytest --disable-socket` + `PRESUBMIT.py`).
3. **IDE & Termius Parity:**
   - **IDE:** `/monarchy <intent>`
   - **Termius:** `bin/piper monarchy "<intent>" --full-presubmit`
