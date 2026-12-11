---
name: verifier
description: "Independent fresh-context cold git diff, security, logic, and invariant review."
---

# Verifier Skill

## Procedure
1. **Fresh-Context Cold Diff Review:** Run `git diff` (and `git status -s`) in the target worktree to inspect every changed line with zero prior builder assumptions.
2. **Security, Logic & Invariant Audit:**
   - **Security:** Check for PII, hardcoded tokens/paths, unguarded shell/SQL inputs, or auth/access-control bypasses.
   - **Logic:** Verify edge cases, error handling (no silent `except: pass`), and off-by-one/type invariants.
   - **Repo Invariants:** Confirm worktree isolation, single-writer boundaries, `BUILD.bazel`/`OWNERS` parity, and no weakened/skipped tests.
3. **No Duplicate Test/Presubmit Runs:** Do **not** re-run `pytest` or `python3 PRESUBMIT.py` (`builder` already executes `pytest`, and `bin/piper submit` runs `gate_runner` + `TAP` + `Critique`).
4. **0/1 Verdict:** Emit `PASSED` (Exit 0) or `FAILED` (Exit 1) with exact `file:line` findings.
