---
trigger: always_on
---
# 🏷️ CANONICAL SRE SESSION & WORKSPACE NAMING ENGINE (AGY IDE)
> **Specification:** Official Google Antigravity Canonical Rules Specification (https://antigravity.google/docs/rules)  
> **Repository:** `$HOME/Projects/FDE-Systems` · Master Canonical Monorepo  
> **Authority:** Non-negotiable system law. Breaches terminate with Exit Code 1.  
> **Continuously active (`always_on`).**

---

## 1. Canonical SRE Session Taxonomy Contract

Every AGY IDE session, CitC workspace, and zsh terminal tab MUST conform to this strict regex:
`^\[(base|production|infra|services/[a-z0-9_]+)\] CL_\d{8}_[a-f0-9]{8} :: (FEAT|FIX|HARDEN|HOTFIX|PERF|AUDIT): [a-z0-9][a-z0-9-]{2,58}[a-z0-9]$`

### Exit Code Contract:
- **Exit Code 0**: Valid canonical session title synced across disk ledger (`.citc/active_session.json`) and terminal OSC title (`\033]0;...\007`).
- **Exit Code 1**: Non-conforming, generic (e.g. `"Session Resume..."`, `"Untitled"`, `"Fix bug"`), or missing CL binding.
- **Exit Code 2**: Corrupt workspace state or I/O failure.

---

## 2. Turn-0 Execution Rule (Mandatory Bootstrap Invariant)

Whenever a new AGY IDE session starts, the agent MUST immediately execute:
```bash
bin/piper session status || bin/piper session bind
```
And the agent MUST echo:
```text
ACTIVE_SESSION: <session_title>
```
as **Line 1** of its first response so the macOS AGY IDE sidebar indexes the canonical title instead of a random hash or truncated prompt.

---

## 3. Ground Truth Ledger & Terminal Sync

1. **State Ledger**: `.citc/active_session.json`
   ```json
   {
     "session_title": "[<package>] CL_<date>_<hex> :: <TYPE>: <slug>",
     "cl_id": "CL_<date>_<hex>",
     "service": "<package>",
     "change_type": "<TYPE>",
     "host": "darwin",
     "updated_at_utc": "<iso8601>"
   }
   ```
2. **macOS Terminal Hook**: `tools/zsh_session_hook.zsh`
   Keeps the active macOS terminal tab and window title pinned to `session_title` (or `[TRUNK] CLEAN` when no CL is active) with zero subshell overhead via pure zsh built-ins.
