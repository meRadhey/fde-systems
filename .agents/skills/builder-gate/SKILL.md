---
name: builder-gate
description: Deterministic 0/1 binary gate for builder changes (dynamic git-diff pytest --disable-socket + PRESUBMIT.py).
---

# `/builder-gate` — Deterministic 0/1 Builder Gate

Runs `python3 tools/builder_gate.py` (stateless, dynamic `git diff` discovery, Exit `0` = PASS, Exit `1` = FAIL).

```bash
python3 tools/builder_gate.py
```
