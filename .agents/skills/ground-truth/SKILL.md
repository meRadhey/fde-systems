---
name: ground-truth
description: "Read-only disk discovery and 0/1 intent contract lock before any code mutation."
---

# Ground-Truth Discovery Skill

## Procedure
1. **Strip 1-Liner:** Parse user request into `{goal, target_path, constraints, exit_0_checks}`.
2. **Ambiguity Gate:** If any requirement is ambiguous, stop and ask max 3 binary questions.
3. **Read-Only Disk Inspection:** Inspect `.agents/hooks.json`, `.citc/active_session.json`, `BUILD.bazel`, `production/port_registry.json`, and target interfaces via `rg` without writing any files.
4. **Lock Contract:** Output verified file paths, symbol names, and exit-0 check commands before handing off to `builder`.
