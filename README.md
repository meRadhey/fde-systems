# FDE-Systems

Canonical Google Piper / Bazel-inspired monorepo for deterministic backend services, SRE automation, and hermetic presubmit verification.

## Architecture

- `base/` — Foundational primitives (POSIX file locks, logging, memory hash sync)
- `net/` — Network and CDP gateway primitives
- `util/` — Deterministic algorithms (currency math, AST boundary visitors, sniper)
- `production/` — SRE daemons, launchd manifests, port registry, headless healer
- `services/` — Isolated domain services (`botmart`, `vqlake`, `idfc_dispute`, `portfolio`, `life_ops`)
- `g3doc/` — Canonical system documentation and runbooks
- `third_party/` — Pinned external dependencies (One-Version Rule)

## Quickstart

```bash
# Check session & CitC status
bin/piper session status || bin/piper session bind

# Allocate an isolated CitC worktree CL
bin/piper cl new "feat: your-change" --worktree

# Run hermetic presubmit shield
python3 PRESUBMIT.py

# Submit certified CL to master
bin/piper submit <CL_ID>
```
