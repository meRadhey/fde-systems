#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Deterministic sub-50ms Stop hook enforcing [1-LINER] and [PROOF_CMD] receipts."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

CONTINUE_REASON = "Dirty tree or unbuilt gap detected: emit [1-LINER] and [PROOF_CMD]."
_TAIL_MAX_BYTES = 16384
_GAP_KEYWORD_RE = re.compile(
    r"\b(?:gap|unbuilt|missing|feature|todo|incomplete|stub|follow[- ]?up)\b",
    re.IGNORECASE,
)


def _read_transcript_tail(transcript_path: str, max_bytes: int = _TAIL_MAX_BYTES) -> str:
    """Reads up to the last max_bytes of transcript_path safely."""
    path = Path(transcript_path)
    if not path.is_file():
        return ""
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes), os.SEEK_SET)
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _is_git_dirty(target_cwd: str) -> bool:
    """Checks git status --porcelain with a 2s timeout."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=target_cwd,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and bool(proc.stdout.strip())


def main() -> int:
    raw_input = sys.stdin.read().strip()
    if not raw_input:
        return 0
    try:
        payload = json.loads(raw_input)
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0

    if payload.get("stop_hook_active") is True:
        return 0

    raw_cwd = payload.get("cwd")
    target_cwd = str(raw_cwd) if isinstance(raw_cwd, str) and Path(raw_cwd).is_dir() else os.getcwd()

    raw_tp = payload.get("transcriptPath") or payload.get("transcript_path")
    tail_text = _read_transcript_tail(raw_tp) if isinstance(raw_tp, str) and raw_tp.strip() else ""

    has_markers = "[1-LINER]" in tail_text and "[PROOF_CMD]" in tail_text
    if has_markers:
        return 0

    is_dirty = _is_git_dirty(target_cwd)
    has_gap_keyword = bool(tail_text and _GAP_KEYWORD_RE.search(tail_text))

    if is_dirty or has_gap_keyword:
        print(json.dumps({"decision": "continue", "reason": CONTINUE_REASON}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
