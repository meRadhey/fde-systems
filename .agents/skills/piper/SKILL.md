---
name: piper
description: Google Canonical Autonomous Piper Engine single-wrapper CLI. Autonomously matches user intent to the correct Triad micro-agent (vqlake, botmart, idfc_dispute, portfolio, life_ops, citadel), runs hermetic presubmit tests (--disable-socket), and executes CitC GCS cloud snapshots. Triggered by /piper.
metadata:
  icon: terminal
---

# `/piper` — Canonical Autonomous Piper Engine Loop

The **`/piper`** slash command provides a zero-friction, single-wrapper autonomous execution loop for the Google Canonical FDE-Systems monorepo (`vqlake`, `botmart`, `idfc_dispute`, `portfolio`, `life_ops`, `citadel`).

> 💡 **ELI10 Concept:**
> Jaise iPhone ke camera me focus karne ke liye alag se button nahi dabana padta—app khud Phase 0 Radar se chehre ko lock karta hai aur fir photo kheenchta hai—waise hi `/piper <vibe task>` bolte hi system pehle Phase 0 Sniper Radar se zameen par exact file aur test lock karta hai, CitC worktree banata hai, aur cloud me save karta hai.

---

## 1. Universal Command Syntax

In Antigravity chat, simply type:
```bash
/piper <intent or task>
```

Or directly from terminal:
```bash
piper "<intent or task>"
```

### Dedicated Subcommands
| Command | Action | CitC Worktree Behavior |
| :--- | :--- | :--- |
| `piper "<intent>"` | Autonomous 1-line SRE intent execution | Phase 0 Sniper Lock -> CitC Worktree -> TAP -> Snapshot |
| `piper lock "<intent>"` | Dry-run Phase 0 Sniper Radar Target Lock | Emits 4-Pillar contract without creating worktrees |
| `piper cl new "<desc>" --worktree` | Allocate new Changelist | Allocates CL and binds dedicated CitC worktree |
| `piper service new <name>` | Scaffold new canonical service | Creates `services/<name>/` with 6/6 parity files + CDP-only rule |
| `piper resume <CL_ID>` | Inspect and resume existing CL | Displays worktree path and 1-click resume command |
| `piper submit <CL_ID>` | TAP + Critique + Submission | Merges to trunk and auto-prunes CitC worktree |
| `piper tap` | Run TAP parallel presubmit | Executes all hermetic tests offline (201+ targets) |

---

## 2. Autonomous Service & Agent Router Matrix

| Intent Keyword / Prefix | Autonomously Routed Agent | Package Scope | Primary Invariants |
| :--- | :--- | :--- | :--- |
| `vqlake-schema: ...` or `tax`, `gst`, `sku` | `vqlake-schema-agent` | `//services/vqlake` | `qty * rate == amount` |
| `vqlake-ledger: ...` or `ledger`, `debit`, `credit` | `vqlake-ledger-agent` | `//services/vqlake` | Double-entry balance |
| `vqlake-zoho: ...` or `zoho`, `invoice sync` | `vqlake-zoho-agent` | `//services/vqlake` | Zero direct SQL |
| `botmart-intent: ...` or `intent`, `lead score` | `botmart-intent-agent` | `//services/botmart` | Probability 0.0-1.0 |
| `botmart-sink: ...` or `lead db`, `dedup` | `botmart-sink-agent` | `//services/botmart` | Single-writer POSIX lock |
| `botmart-cdp: ...` or `sniper`, `cdp`, `scrape` | `botmart-cdp-agent` | `//services/botmart` | `ThrottleInterval=30` |
| `idfc-dossier: ...` or `dossier`, `sovereign voice` | `idfc-dossier-agent` | `//services/idfc_dispute` | Zero emotional fluff |
| `idfc-fsm: ...` or `fsm`, `state`, `parity gate` | `idfc-fsm-agent` | `//services/idfc_dispute` | `rbi_parity_filed == True` |
| `idfc-dispatch: ...` or `tat`, `speed post`, `ombudsman` | `idfc-dispatch-agent` | `//services/idfc_dispute` | 30-Day statutory TAT countdown |
| `portfolio-schema: ...` or `units`, `holding`, `asset class` | `portfolio-schema-agent` | `//services/portfolio` | `units * nav == value` |
| `portfolio-valuation: ...` or `wealth`, `valuation`, `pnl` | `portfolio-valuation-agent` | `//services/portfolio` | Allocation sum 100.0% |
| `portfolio-sync: ...` or `indmoney`, `sync`, `networth` | `portfolio-sync-agent` | `//services/portfolio` | Single-writer POSIX lock |
| `lifeops-schema: ...` or `life_ops`, `policy`, `insurance`, `bill` | `lifeops-schema-agent` | `//services/life_ops` | `amount + late_fee == total_payable` |
| `lifeops-engine: ...` or `escalation`, `due date`, `countdown` | `lifeops-engine-agent` | `//services/life_ops` | T-30/T-15/T-7/T-1 state machine |
| `lifeops-dispatch: ...` or `reminder`, `notify`, `dedup` | `lifeops-dispatch-agent` | `//services/life_ops` | Idempotent POSIX file lock |

---

## 3. Autonomous Execution Protocol (Google CitC Lifecycle)

When user invokes `/piper <task>`:
1. **Phase 0: SRE Sniper Radar**: Anchors user's vibe language to real POSIX file bytes using hardware ripgrep (`rg`) and AST analysis. Emits the 4-Pillar Receipt (`[TARGET]`, `[EVIDENCE]`, `[DELTA]`, `[GATE]`). If ungrounded, hard fails with Exit Code 1.
2. **CitC Worktree Allocation**: Allocates an immutable CL ID (`CL_YYYYMMDD_<hash>`) and spins up an isolated CitC Git Worktree at `.citc/stream_<cl_id>`.
3. **Hermetic Domain Tests**: Runs domain unit tests hermetically inside the CitC worktree using the locked target test.
4. **Root TAP Presubmit**: Runs all parallel unit tests hermetically offline (`--disable-socket`) inside the CitC worktree.
5. **Critique OWNERS Review**: Validates directory-level `OWNERS` manifests.
6. **CitC Cloud Snapshot**: Syncs the stream snapshot to Google Cloud Storage (GCS) Always Free Tier.
7. **1-Click Entry Telemetry**: Emits the 1-click command to enter that isolated CitC workspace:
   ```bash
   cd <repo>/.citc/stream_<cl_id> && /session-resume --stream stream_<cl_id>
   ```
8. **Clean Submission**: When work is verified, running `bin/piper submit <CL_ID>` certifies the CL and auto-prunes the CitC worktree.
