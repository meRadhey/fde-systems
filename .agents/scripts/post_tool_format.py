#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""PostToolUse formatter and syntax gate for FDE-Systems Monorepo."""

import json
import py_compile
import subprocess
import sys
from pathlib import Path


def _extract_path(data: dict) -> str:
    """Extracts target file path from toolCall.args.Path or args.path."""
    tc = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
    tc_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    top_args = data.get("args") if isinstance(data.get("args"), dict) else {}
    return str(
        tc_args.get("Path")
        or tc_args.get("path")
        or top_args.get("Path")
        or top_args.get("path")
        or ""
    )


def main() -> int:
    raw_input = sys.stdin.read().strip()
    if not raw_input:
        print(json.dumps({"status": "ok"}))
        return 0

    try:
        data = json.loads(raw_input)
    except json.JSONDecodeError:
        print(json.dumps({"status": "ok"}))
        return 0

    if not isinstance(data, dict):
        print(json.dumps({"status": "ok"}))
        return 0

    target_path_str = _extract_path(data)
    if not target_path_str:
        print(json.dumps({"status": "ok"}))
        return 0

    target_path = Path(target_path_str)
    if not target_path.is_file():
        print(json.dumps({"status": "ok"}))
        return 0

    if target_path.name.endswith(".py"):
        try:
            py_compile.compile(str(target_path), doraise=True)
        except (py_compile.PyCompileError, SyntaxError) as exc:
            print(json.dumps({"status": "error", "reason": str(exc)}))
            return 1
    elif target_path.name == "BUILD.bazel" or target_path.name.endswith(".bzl"):
        subprocess.run(
            ["/opt/homebrew/bin/buildifier", str(target_path)],
            check=False,
            capture_output=True,
            text=True,
        )

    print(json.dumps({"status": "ok"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
