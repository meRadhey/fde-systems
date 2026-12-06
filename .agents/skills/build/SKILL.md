---
name: build
description: Autonomous builder skill for FDE-Systems monorepo. Executes scoped implementation, BUILD.bazel updates, and hermetic pytest verification inside isolated CitC worktrees.
metadata:
  icon: hammer
---

# `/build` — Canonical Autonomous Builder Skill

Executes scoped implementation inside isolated `.citc/` worktrees following Google SRE monorepo standards:

1. **Scope Lock**: Locate target files with `rg` before reading or editing.
2. **Starlark & Schema Parity**: Keep `BUILD.bazel` targets and Pydantic V2 schemas synchronized.
3. **Hermetic Verification**: Run `pytest --disable-socket` on modified packages, then run `python3 PRESUBMIT.py` (Exit Code 0) before `bin/piper submit <CL_ID>`.
