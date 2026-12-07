---
name: audit
description: Missing-file-safe audit of .citc/session_usage.jsonl, .citc/pre_tool_guard_audit.jsonl, and bin/piper citc status.
---

# Control-Plane Audit Skill

Run a missing-file-safe audit of the local CitC control-plane ledgers and trunk seal status:

1. **Session Usage Ledger (`.citc/session_usage.jsonl`)**:
   - Check if `.citc/session_usage.jsonl` exists.
   - If missing, report `MISSING (0 entries)` without failing.
   - If present, count lines (`wc -l`) and inspect the last 5 entries for token/cost anomalies.

2. **Pre-Tool Guard Audit (`.citc/pre_tool_guard_audit.jsonl`)**:
   - Check if `.citc/pre_tool_guard_audit.jsonl` exists.
   - If missing, report `MISSING (0 entries)` without failing.
   - If present, count lines (`wc -l`) and summarize any `deny` decisions.

3. **CitC Trunk Status (`bin/piper citc status`)**:
   - Run `bin/piper citc status` and report the trunk seal state (`SEALED` vs `UNSEALED`).

## Execution Command
```bash
python3 -c '
from pathlib import Path
for p in [".citc/session_usage.jsonl", ".citc/pre_tool_guard_audit.jsonl"]:
    fp = Path(p)
    print(f"{p}: {len(fp.read_text().splitlines())} lines" if fp.is_file() else f"{p}: MISSING (0 entries)")
' && python3 tools/cost_receipt.py .citc/session_usage.jsonl && bin/piper citc status
```
