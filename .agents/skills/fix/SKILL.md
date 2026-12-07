---
name: fix
description: Autonomous zero-human bug and outage remediation skill. Loads target service g3doc/<service>_master_runbook_sre_architecture.md and runs bin/piper monarchy in an isolated CitC worktree until pytest and PRESUBMIT.py return Exit Code 0.
---

# `/fix` — Autonomous Closed-Loop Incident Remediation

## 1. Detect Active Service
```bash
bin/piper session status
```
- Resolve `service` from `.citc/active_session.json` (`base`, `production`, `infra`, or `services/<name>`).

## 2. Load Master SRE Runbook
- Service target: `g3doc/<service>_master_runbook_sre_architecture.md`
- Core infra fallback: `g3doc/control_plane_master_runbook_sre_architecture.md`
- Lock target & blast radius: `bin/piper lock "<service>: <intent>"` and `bin/piper kythe blast-radius <file>`.

## 3. Isolated CitC Worktree & Monarchy Loop
```bash
bin/piper cl new "<service>: <fix-slug>" --worktree
bin/piper monarchy "<service>: <intent>" --full-presubmit
pytest -q && python3 PRESUBMIT.py
```
- Iterate minimal patches within package `OWNERS` + `BUILD.bazel` visibility until Exit Code 0.

## 4. Atomic Submit
```bash
bin/piper submit <CL_ID>
```
