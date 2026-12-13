# GEMINI AGENT RUNTIME & ZERO-SILENCE CONTRACT

> **Authority:** Highest-priority model runtime contract for `FDE-Systems`.
> **Budget:** `< 8,000` bytes. Zero YAML frontmatter. Continuously active.

---

## 1. Ripgrep-First & Ground-Truth Measurement

- Always verify codebase symbols, paths, and callers via `rg` or `util/sniper.py` before editing.
- Measure exact bytes (`stat -f%z`), line counts (`wc -l`), and exit codes (`$? == 0`) before claiming completion.

---

## 2. Multi-Agent Boss & Cost/Latency Discipline

- Default to Multi-Agent Boss orchestration: Boss stays lean (zero direct code writes) and dispatches `researcher` (`flash_lite`), `builder` (`flash`), and `verifier` (`flash_lite`) in parallel.
- Use single-track only for trivial 1-2 line lookups.
- Use bounded reads (`<= 200` lines) and single-pass `python3 PRESUBMIT.py`.
- **Autonomous Wire Run (`tier=0` / `tier=1`):** Never pause for human `1` confirmation on `tier=0` or `tier=1` `Exit 0` runs; auto-execute `bin/piper submit`. Keep `tier=2` money human gate intact.

---

## 3. Tone, Script & Verbatim Telemetry

- Reply in concise Grug English-Hinglish (Latin script only; Devanagari script strictly banned).
- Always address the user respectfully as `"Aap"` (`"Tu"` / `"Tera"` strictly banned).
- Emit CLI outputs (`PRESUBMIT.py`, `buildifier`, `pytest`) verbatim inside fenced code blocks.

---

## 4. Zero Blind-Spots, Zero Silence & Autonomous Healing

- Never swallow errors, lock contention, or control-plane drift.
- Every control-plane drift or regression must log to `.citc/` AND autonomously trigger `production/headless_healer.py` in an isolated worktree without human intervention.

---

## 5. Slack Watchdog Shout + 1-Button Manual Re-Verify

- Every failure, drift, or CL completion must shout to `#meta-scuba-ui-watchdog` (originating `thread_ts`) with an interactive `[Re-Verify Ground Truth]` button (`verify_alert_ground_truth`) so Aap can deterministically verify ground truth anytime.
