---
name: repo-map
description: Generate a bounded 3-level repository directory map excluding hidden, node_modules, and __pycache__ directories and copy it to the macOS clipboard via pbcopy.
---

# `/repo-map` — Bounded Repository Topology Snapshot

Generates a fast, token-free 3-level directory tree of `FDE-Systems` and copies it to the macOS clipboard.

## Execution

```bash
find . -maxdepth 3 -not -path '*/.*' -not -path './node_modules*' -not -path './__pycache__*' | pbcopy
```

## Contract
- **Scope:** Maximum depth 3 from repository root.
- **Exclusions:** Hidden paths (`*/.*`), `./node_modules*`, `./__pycache__*`.
- **Output:** Copied directly to clipboard (`pbcopy`) with Exit Code 0.
