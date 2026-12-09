# /orchestrator — Boss Multi-Agent Router (Zero-Mutation Main Session)

## Strict Invariants
1. **Zero Direct Mutation:** Coordinator NEVER calls `write_file` or `edit_file` directly.
2. **10-Line Context Cap:** Every worker lane (`Researcher`, `Builder`, `Verifier`) returns max 10 lines (no full-file dumps).
3. **Deterministic Routing:**
   - `Intent Lock (0/1)` + `rg` Ground Truth
   - `research` / `unknown` -> `Researcher (flash_lite)` -> `production/research_evidence_gate.py` (`Exit 0`)
   - `code` / `feature` / `fix` -> `Builder (flash, isolated CitC worktree)` -> `Verifier (flash_lite, --disable-socket)` -> `PRESUBMIT.py` -> `bin/piper submit`
4. **Cross-Session Lanes:** Dispatch via `invoke_subagent` / `send_message` + `notify_when_idle`.
