---
trigger: always_on
description: "Enforces 0.0% assumption disk-first discovery, isolated CitC worktrees, CONTROL_PLANE_FREEZE, Lineage+Kythe gates, and 360-degree zero-silence self-healing."
---

# SRE Zero-Blindspot Rule (Google Antigravity 2026)

## 1. Zero Assumptions (Disk-First Discovery)
- Always run read-only disk discovery (`ground-truth` skill / `researcher` subagent) before any edit.
- Inspect `.agents/hooks.json`, `.citc/active_session.json`, `BUILD.bazel`, and `PRESUBMIT.py` before mutating files.

## 2. Isolation & SRE Laws
- **Worktree Isolation:** All edits must run inside an isolated `.citc/stream_<cl_id>` worktree. `master` remains POSIX read-only.
- **CONTROL_PLANE_FREEZE:** Non-`services/*` control-plane mutations require `POSTMORTEM-\d+` / `ROI:` metadata and `unlock_metadata` in `.citc/active_session.json`.
- **Observability & Rollout:** Enforce `Dapper` tracing, `progressive_rollout.py` (`1%->5%->25%->100%`), `MAX_RETRIES=2` circuit breaker, `0/1` binary hermetic tests, and zero silent `except: pass`.

## 3. 360-Degree Self-Healing & Watchdog
- Any failure, drift, or breach triggers a loud `<!channel>` shout in `#meta-scuba-ui-watchdog` (`originating thread_ts`) + `.citc/` audit + macOS `osascript` Basso Dead-Man's Switch (`.citc/unacked_shouts.jsonl`).
- Autonomously dispatch `production/headless_healer.py` in an isolated worktree, post a verified GREEN canonical reply in `originating thread_ts`, and include the mandatory `[Re-Verify Ground Truth]` (`verify_alert_ground_truth`) button.

## 4. Mandatory Exit-0 Gates (Zero Skip)
Every CL must pass all gates with Exit Code 0:
1. `pytest`
2. `bin/piper lineage`
3. `bin/piper kythe`
4. `python3 PRESUBMIT.py`
5. `bin/piper submit`
6. `bin/piper citc status`
