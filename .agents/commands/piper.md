---
name: piper
description: Google Canonical Autonomous Piper Engine single-wrapper CLI. Autonomously allocates hermetic CitC worktree, routes Triad micro-agent, runs hermetic tests, executes GCS snapshot, and outputs 1-click entry anchor.
---

# `/piper` — Google Canonical Autonomous Piper Engine (Hermetic CitC Loop)

Executes the autonomous Google CitC development lifecycle for the FDE-Systems monorepo via `$HOME/.local/bin/piper` or `bin/piper`.

## Operational Mandate: Option B (Hermetic CitC Worktree Loop)

When `/piper <intent>` is called:
1. Parse the user intent and execute:
   ```bash
   piper "<intent>"
   ```
2. The Piper engine autonomously:
   - Matches intent prefix (e.g. `vqlake-schema:`, `vqlake-zoho:`, `botmart-intent:`, `idfc-dossier:`, `portfolio-sync:`) to the target Triad micro-agent.
   - Allocates an immutable CL ID (`CL_YYYYMMDD_<hash>`) and creates an isolated Git worktree at `.citc/stream_<cl_id>`.
   - Initializes the isolated stream session registry in `.agents/sessions/<stream>.json`.
   - Runs agent domain unit tests and TAP parallel presubmit tests (`--disable-socket`) hermetically inside the CitC worktree.
   - Evaluates directory-level Critique `OWNERS` manifests.
   - Syncs the stream snapshot to GCS Always Free Tier bucket (`gs://fde-piper-citc-0538492463`).
   - Emits the 1-click copy/paste resume command:
     `cd <repo>/.citc/stream_<cl_id> && /session-resume --stream stream_<cl_id>`
3. Present the 5-valve autopsy receipt with verbatim CLI telemetry, exact byte measurements (`stat -f%z`), and the 1-click resume entry command.

## Subcommand Reference

```bash
# 1-Line Autonomous Intent Execution (Option B)
piper "<service>: <task>"

# Explicit CL Allocation with Dedicated Worktree
piper cl new "<description>" --worktree

# Inspect and Resume Existing CL Worktree
piper resume <CL_ID>

# TAP Hermetic Presubmit
piper tap

# Submit CL to Trunk and Auto-Prune Worktree
piper submit <CL_ID>
```
