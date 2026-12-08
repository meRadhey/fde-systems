---
name: monarchy
description: Run King/Scout/Surgeon/Guard Monarchy orchestration in an isolated CitC worktree for IDE & Termius, wired to full Google SRE pillars. Triggered by /monarchy.
metadata:
  icon: terminal
---

# `/monarchy` — Full Google SRE Multi-Agent Orchestration

Executes the **King / Scout / Surgeon / Guard** pipeline in an isolated CitC worktree for both **Antigravity IDE** and **Termius** CLI.

## 1. IDE Multi-Agent Pipeline (Lean Coordinator)

When `/monarchy <intent>` is invoked in Antigravity IDE:
1. **Auto-Grill (`ask_question`):** If `<intent>` is ambiguous, missing, or high-blast-radius, stop and call `ask_question` first.
2. **King (Main Session):** Stays lean (zero direct `edit_file`/`write_file`). Delegates via `invoke_subagent`:
   - **Scout (`TypeName="researcher"`, `Model="flash_lite"`):** Runs `bin/piper lock "<intent>"`, `rg`, and `util/kythe.py` blast-radius. Ensures `<worktree>/.citc/read_receipts.jsonl` is populated so `sniper_pre_tool_hook.py` does not block edits (`SNIPER_LOCK_FAILED`).
   - **Surgeon (`TypeName="builder"`, `Model="flash"`, `Workspace="branch"`):** Executes TDD Red -> Minimal Patch -> Green inside isolated CitC worktree (`WorktreeLifecycleManager`), respecting `pre_tool_guard.py`, `flake_quarantine.py`, and `circuit_breaker.py`.
   - **Guard (`TypeName="verifier"`, `Model="flash_lite"`):** Runs `pytest --disable-socket`, `python3 PRESUBMIT.py`, `buildifier --mode=check -r .`, and `production/gate_runner.py` (binary **Exit `0` / `1`**).
3. **Submit & Canary:** On Exit `0`, run `bin/piper submit <CL_ID>` (Rapid Canary `canary_metrics.py` + `rollback_controller.py`). On Exit `1`, trigger `production/headless_healer.py` (`MAX_HEAL_ATTEMPTS=2`).

## 2. Termius / Headless CLI

```bash
# Dry-run blast-radius preview first (Recommended)
bin/piper monarchy "<service_or_scope>: <intent>" --dry-run

# Full presubmit execution
bin/piper monarchy "<service_or_scope>: <intent>" --full-presubmit
```

## Supported Flags

| Flag | Purpose |
| :--- | :--- |
| `--dry-run` | Run Scout + plan without mutating files |
| `--full-presubmit` | Execute full `PRESUBMIT.py` in `GuardAgent` |
| `--schema-check` | Run Pillar 19 Schema & Wire Breaking Gate |
| `--cl-id <CL_ID>` | Bind to an existing CL (`CL_YYYYMMDD_<8hex>`) |
| `--json` | Emit machine-readable `MonarchyReceipt` JSON |
