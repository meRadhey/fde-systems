---
name: builder
description: "Worktree-isolated TDD implementation enforcing Google Backend SRE laws and 0/1 hermetic tests."
---

# Builder Skill

## Procedure
1. **Worktree Entry:** Enter `.citc/stream_<cl_id>` isolated worktree. Ensure `unlock_metadata` is set in `.citc/active_session.json` if touching non-`services/*` control-plane paths.
2. **Red Phase (TDD):** Write `0/1` hermetic tests first (`--disable-socket`, worker-safe, `<=10s` per test).
3. **Green Phase:** Implement minimal code with `MAX_RETRIES=2` circuit breaker, `Dapper` spans, zero silent `except: pass`, zero hardcoded secrets (`CheckPIIAndSecretGate`), and keep `BUILD.bazel` targets + Pydantic V2 schemas synchronized.
4. **Handoff & Submit:** Pass mutated file list and test commands to `verifier` (Maker-Checker: no self-submit). Submit via `bin/piper submit <CL_ID>` only after `verifier` Exit Code 0.
