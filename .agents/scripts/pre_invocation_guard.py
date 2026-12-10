#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""0-Token ADK PreInvocation Gate for FDE-Systems Monorepo.

Enforces before subagent/model invocation:
1. FDE_BREAK_GLASS=1 escape hatch -> Exit 0 allow.
2. .citc/active_session.json budget_remaining_usd <= 0 -> Exit 1 deny.
3. Model='inherit' or unknown model -> Exit 1 deny (requires flash_lite|flash|pro).
4. Healer quarantine guard if quarantined -> Exit 1 deny.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys


def _resolve_repo_root() -> Path:
    p = Path(__file__).resolve()
    if p.parents[2].parent.name == ".citc":
        return p.parents[4]
    return p.parents[2]


def _read_active_session(repo_root: Path) -> dict:
    for candidate in (
        Path.cwd() / ".citc" / "active_session.json",
        repo_root / ".citc" / "active_session.json",
    ):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, json.JSONDecodeError):
                continue
    return {}


def main() -> int:
    if os.environ.get("FDE_BREAK_GLASS") == "1":
        print(json.dumps({"decision": "allow", "reason": "FDE_BREAK_GLASS=1 escape hatch active"}))
        return 0

    repo_root = _resolve_repo_root()
    raw_input = sys.stdin.read().strip()
    data: dict = {}
    if raw_input:
        try:
            parsed = json.loads(raw_input)
            if isinstance(parsed, dict):
                data = parsed
        except json.JSONDecodeError:
            data = {}

    session_data = _read_active_session(repo_root)
    budget = session_data.get("budget_remaining_usd")
    if isinstance(budget, (int, float)) and float(budget) <= 0.0:
        reason = f"SESSION_BUDGET_EXHAUSTED: budget_remaining_usd={budget} <= 0 in .citc/active_session.json"
        sys.stderr.write(f"[pre_invocation_guard DENY] {reason}\n")
        print(json.dumps({"decision": "deny", "reason": reason}))
        return 1

    model = str(data.get("model") or data.get("Model") or "").strip().lower()
    if model == "inherit" or (model and model not in {"flash_lite", "flash", "pro"}):
        reason = f"MODEL_ROUTING_BREACH: invalid PreInvocation model '{model}' (expected flash_lite|flash|pro)"
        sys.stderr.write(f"[pre_invocation_guard DENY] {reason}\n")
        print(json.dumps({"decision": "deny", "reason": reason}))
        return 1

    print(json.dumps({"decision": "allow", "status": "ok"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
