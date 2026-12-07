---
name: verifier
description: "Independent fresh-context 0/1 verification, Lineage/Kythe/PRESUBMIT audit, and 360-degree watchdog self-healing."
---

# Verifier Skill

## Procedure
1. **Strict Integrity:** Never weaken, skip, or relax tests. Run in fresh unbiased context.
2. **Mandatory Exit-0 Gate Battery:**
   - `pytest`
   - `bin/piper lineage`
   - `bin/piper kythe`
   - `python3 PRESUBMIT.py`
   - `bin/piper submit`
   - `bin/piper citc status`
3. **360-Degree Self-Healing on Failure:**
   - Trigger loud `<!channel>` shout in `#meta-scuba-ui-watchdog` (`originating thread_ts`) + macOS `osascript` Basso Dead-Man's Switch (`.citc/unacked_shouts.jsonl`).
   - Run `production/headless_healer.py` in isolated worktree.
   - Post verified GREEN canonical reply in `originating thread_ts` with `[Re-Verify Ground Truth]` (`verify_alert_ground_truth`) button.
