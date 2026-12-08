---
name: monarchy
description: Run King/Scout/Surgeon/Guard Monarchy orchestration in an isolated CitC worktree for IDE & Termius. Triggered by /monarchy.
metadata:
  icon: terminal
---

# `/monarchy` — Autonomous King/Scout/Surgeon/Guard Orchestration

Executes `bin/piper monarchy` inside an isolated CitC worktree for both **Antigravity IDE** and **Termius** CLI sessions.

## Usage

- **Preview / Blast-Radius First (Recommended):**
  ```bash
  bin/piper monarchy "<service_or_scope>: <intent>" --dry-run
  ```
- **IDE Chat:**
  ```text
  /monarchy <service_or_scope>: <intent>
  ```
- **Termius / Shell:**
  ```bash
  bin/piper monarchy "<service_or_scope>: <intent>" --full-presubmit
  ```

## Supported Flags

| Flag | Purpose |
| :--- | :--- |
| `--dry-run` | Run Scout + plan without mutating files |
| `--full-presubmit` | Execute full `PRESUBMIT.py` in `GuardAgent` |
| `--schema-check` | Run Pillar 19 Schema & Wire Breaking Gate |
| `--cl-id <CL_ID>` | Bind to an existing CL (`CL_YYYYMMDD_<8hex>`) |
| `--json` | Emit machine-readable JSON receipt |
