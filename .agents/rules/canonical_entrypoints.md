---
trigger: always_on
---
# Canonical Entrypoints & Autonomous Triggers (Turn-0 Boss Reference)

## 1. Zero-Human Autonomous Lifecycle (`~/.gemini/config/hooks.json`)
| Hook Event | Script | Contract |
| :--- | :--- | :--- |
| `SessionStart` | `global_session_resume.py` | Emits `{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}` before Turn 1 (`{injectSteps: []}` if empty) |
| `Stop` | `global_session_close.py` | Extracts `recent_user_prompts`, `last_agent_summary`, and `title` from `transcriptPath` -> saves to `<stream>.json` & `handoff.json` |
| `PostToolUse` | `post_tool_lifecycle_test.py` | Auto-runs `pytest test_session_lifecycle_hooks.py` on `global_session_*.py` edits |

## 2. Backend SRE Canonical Commands (`bin/piper` — Dynamic `services/*` Discovery)
| Stage | Exact Command | Purpose |
| :--- | :--- | :--- |
| Target Lock | `bin/piper lock "<intent>"` | Phase 0 Sniper Radar ground-truth lock |
| CitC Workspace | `bin/piper citc sync \| seal \| unseal \| status` | Hermetic snapshot & FUSE trunk seal |
| Changelist | `bin/piper cl new "<desc>" --worktree \| patch \| list` | Isolated CL & worktree allocation |
| AST Impact | `bin/piper kythe who-calls \| blast-radius <file>` | Callers & blast-radius audit |
| Presubmit | `bin/piper tap` | Hermetic unit tests (`--disable-socket`) + `PRESUBMIT.py` |
| Test Radar | `bin/piper sponge stats \| flaky \| history` | DuckDB test flight recorder |
| Code Review | `bin/piper critique` | Dual-lane independent verifier gate |
| Multi-Package | `bin/piper rosie "<intent>"` (`lsc`) | Large-scale change across `services/*` |
| Atomic Submit | `bin/piper submit <CL_ID>` | 5-gate merge to `master` + worktree prune |
| Canary Release | `bin/piper rapid list \| canary <svc>` | 4-valve push-on-green canary probe |
| Health Audit | `bin/piper doctor` | 5-cage system invariant check |
| Session Bind | `bin/piper session bind \| status` | Canonical SRE session & tab naming engine |

## 3. Frontend / Antigravity CLI Canonical Commands (`agy`)
| Action | Exact Command / Trigger | Purpose |
| :--- | :--- | :--- |
| Continue / Resume | `agy -c` / `agy --conversation <id>` / `/resume` | Instant last-session or CID resume |
| Compaction / Branch | `/compact [msg]` / `/fork` / `/rewind` | Checkpoint compact, parallel clone, or rollback |
| Autonomous / Swarm | `/goal <obj>` / `/swarm <task>` / `/learn` | Unattended loop, worker board, persistent rule capture |
| Headless CI | `agy -p "<prompt>" --output-format json` | Non-interactive structured automation |
| Hooks Inspect | `/hooks` | Inspect `SessionStart`, `PreToolUse`, `PostToolUse`, `Stop` |
