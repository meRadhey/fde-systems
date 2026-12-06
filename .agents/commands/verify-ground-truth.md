---
description: 100% read-only, zero-mutation deterministic audit of trunk seal, hooks, PRESUBMIT, forensic_gate, GitHub tree SHA parity, and watchdog liveness
---

# `/verify-ground-truth` — Read-Only Deterministic Ground Truth Audit

Execute the following 100% read-only checks (zero file mutations, zero worktree creation):

1. **Master Clean & POSIX Read-Only (`chmod a-w`)**:
   ```bash
   git status --porcelain
   ```
2. **Hooks & Fail-Closed Guard**:
   Verify `.agents/hooks.json`, `.git/hooks/pre-commit`, `.git/hooks/pre-push` exist and are executable, and `scripts/pre_tool_guard.py` is fail-closed.
3. **PRESUBMIT.py**:
   ```bash
   python3 PRESUBMIT.py
   ```
4. **IDFC Forensic Gate**:
   ```bash
   PYTHONPATH=. python3 services/idfc_dispute/forensic_gate.py
   ```
5. **Local `master^{tree}` SHA == Remote `meRadhey/fde-systems` `refs/heads/main` SHA**:
   ```bash
   git rev-parse master^{tree}
   git ls-remote origin refs/heads/main
   ```
6. **Watchdog Liveness & Empty Unacked Shouts**:
   ```bash
   launchctl list | grep com.fde.piper.watchdog
   test ! -s .citc/unacked_shouts.jsonl
   ```

Emit `GROUND_TRUTH=PASS | EXIT=0` if all 6 pass (Exit Code 0), or `GROUND_TRUTH=FAIL | GATE=<name> | EXIT=1` (Exit Code 1).
